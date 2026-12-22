#!/usr/bin/env python3
"""Unit tests for /home/frontstreet/.local/bin/t3-verify."""

from __future__ import annotations

import contextlib
import errno
import importlib.machinery
import importlib.util
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest import mock

T3_VERIFY_PATH = Path("/home/frontstreet/.local/bin/t3-verify")


def _load_t3_verify():
    loader = importlib.machinery.SourceFileLoader("t3_verify_under_test", str(T3_VERIFY_PATH))
    spec = importlib.util.spec_from_loader("t3_verify_under_test", loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["t3_verify_under_test"] = mod
    loader.exec_module(mod)
    return mod


t3v = _load_t3_verify()


def _make_span(
    name: str,
    *,
    tag: str = "Success",
    cause: str = "",
    trace_id: str = "trace-1",
    span_id: str = "span-1",
    parent_span_id: str | None = None,
    end_ns: int = 0,
    duration_ms: float = 12.0,
    attributes: dict[str, Any] | None = None,
    events: list[dict[str, Any]] | None = None,
) -> str:
    obj: dict[str, Any] = {
        "type": "effect-span",
        "name": name,
        "traceId": trace_id,
        "spanId": span_id,
        "startTimeUnixNano": str(max(0, end_ns - int(duration_ms * 1_000_000))),
        "endTimeUnixNano": str(end_ns),
        "durationMs": duration_ms,
        "exit": {"_tag": tag} if tag == "Success" else {"_tag": tag, "cause": cause},
        "attributes": attributes or {},
        "events": events or [],
    }
    if parent_span_id is not None:
        obj["parentSpanId"] = parent_span_id
    return json.dumps(obj, separators=(",", ":"))


class TestCheckTraces(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_root = Path(self._tmp.name)
        self.logs_dir = self.tmp_root / "logs"
        self.caches_dir = self.tmp_root / "caches"
        self.logs_dir.mkdir(parents=True)
        self.caches_dir.mkdir(parents=True)
        self.started_at = datetime(2026, 12, 17, 3, 5, 23, tzinfo=timezone.utc)
        self.cutoff_ns = int(self.started_at.timestamp() * 1_000_000_000)
        self.runtime = {
            "pid": 13903,
            "startedAt": self.started_at.isoformat().replace("+00:00", "Z"),
            "serverVersion": "0.1.17-nightly.20261217.6347",
        }

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _ns(self, offset_s: float) -> int:
        return self.cutoff_ns + int(offset_s * 1_000_000_000)

    def _write_trace(self, filename: str, lines: list[str], *, mtime_offset_s: float = 10.0) -> Path:
        path = self.logs_dir / filename
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        mtime = self.started_at.timestamp() + mtime_offset_s
        os.utime(path, (mtime, mtime))
        return path

    def _run_check_traces(self, *, max_probe_s: float = 60.0) -> Any:
        with (
            mock.patch.object(t3v, "LOGS", self.logs_dir),
            mock.patch.object(t3v, "CACHES", self.caches_dir),
            mock.patch.object(t3v, "HOME", self.tmp_root),
            mock.patch.object(t3v, "USERDATA", self.tmp_root / "userdata"),
            mock.patch.object(t3v, "read_server_probe_timeout_s", return_value=max_probe_s),
        ):
            return t3v.check_traces(self.runtime, server_alive=True, server_healthy=True)

    def test_v2_subscribe_thread_unwind_across_rotated_files_suppressed(self) -> None:
        tid = "tid-v2-sub-thread"
        cause = "InterruptError: All fibers interrupted without error\n    at sqlite"
        # Child spans unwind first into rotated .1 file; root span lands in active file.
        self._write_trace(
            "server.trace.ndjson.1",
            [
                _make_span("sqlite", tag="Interrupted", cause=cause, trace_id=tid, span_id="s8", parent_span_id="s7", end_ns=self._ns(607.1)),
                _make_span("ProjectionStore.retainedWindowRows", tag="Interrupted", cause=cause, trace_id=tid, span_id="s7", parent_span_id="s6", end_ns=self._ns(607.11)),
                _make_span("ProjectionStore.readCanonicalProjection", tag="Interrupted", cause=cause, trace_id=tid, span_id="s6", parent_span_id="s5", end_ns=self._ns(607.12)),
                _make_span("ProjectionStore.readProjection", tag="Interrupted", cause=cause, trace_id=tid, span_id="s5", parent_span_id="s4", end_ns=self._ns(607.13)),
                _make_span("ROLLBACK", tag="Success", trace_id=tid, span_id="s4b", parent_span_id="s4", end_ns=self._ns(607.14)),
                _make_span("sql.transaction", tag="Interrupted", cause=cause, trace_id=tid, span_id="s4", parent_span_id="s3", end_ns=self._ns(607.15)),
                _make_span("OrchestratorV2.getThreadSnapshotWindow", tag="Interrupted", cause=cause, trace_id=tid, span_id="s3", parent_span_id="s2", end_ns=self._ns(607.16)),
                _make_span("ws.orchestrationV2.threadSnapshotThenLive", tag="Interrupted", cause=cause, trace_id=tid, span_id="s2", parent_span_id="s1", end_ns=self._ns(607.17)),
                _make_span("ws.orchestrationV2.subscribeThread", tag="Interrupted", cause=cause, trace_id=tid, span_id="s1", parent_span_id="s0", end_ns=self._ns(607.18)),
            ],
            mtime_offset_s=608.0,
        )
        self._write_trace(
            "server.trace.ndjson",
            [
                _make_span(
                    "ws.rpc.orchestration.subscribeThread",
                    tag="Interrupted",
                    cause=cause,
                    trace_id=tid,
                    span_id="s0",
                    parent_span_id=None,
                    end_ns=self._ns(607.19),
                    attributes={"rpc.transport": "websocket", "rpc.method": "orchestration.subscribeThread"},
                ),
            ],
            mtime_offset_s=610.0,
        )
        res = self._run_check_traces()
        self.assertEqual(res.status, "PASS")
        self.assertEqual(res.summary, "0 unexpected error spans since startup")
        self.assertEqual(res.details, [])

    def test_v2_subscribe_shell_unwind_suppressed(self) -> None:
        tid = "tid-v2-sub-shell"
        cause = "InterruptError: All fibers interrupted without error"
        self._write_trace(
            "server.trace.ndjson",
            [
                _make_span("sqlite", tag="Interrupted", cause=cause, trace_id=tid, span_id="s4", parent_span_id="s3", end_ns=self._ns(300.1)),
                _make_span("sql.transaction", tag="Interrupted", cause=cause, trace_id=tid, span_id="s3", parent_span_id="s2", end_ns=self._ns(300.2)),
                _make_span("ws.orchestrationV2.loadShellSnapshot", tag="Interrupted", cause=cause, trace_id=tid, span_id="s2", parent_span_id="s1", end_ns=self._ns(300.3)),
                _make_span("ws.orchestrationV2.subscribeShell", tag="Interrupted", cause=cause, trace_id=tid, span_id="s1", parent_span_id="s0", end_ns=self._ns(300.4)),
                _make_span(
                    "ws.rpc.orchestration.subscribeShell",
                    tag="Interrupted",
                    cause=cause,
                    trace_id=tid,
                    span_id="s0",
                    parent_span_id=None,
                    end_ns=self._ns(300.5),
                    attributes={"rpc.transport": "websocket"},
                ),
            ],
        )
        res = self._run_check_traces()
        self.assertEqual(res.status, "PASS")
        self.assertEqual(res.details, [])

    def test_non_subscription_sqlite_and_orchestrator_interrupts_never_suppressed(self) -> None:
        cause = "InterruptError: All fibers interrupted without error"
        self._write_trace(
            "server.trace.ndjson",
            [
                # Unary (non-subscribe) RPC
                _make_span("sqlite", tag="Interrupted", cause=cause, trace_id="tid-unary", span_id="u2", parent_span_id="u1", end_ns=self._ns(400.1)),
                _make_span("OrchestratorV2.getThreadSnapshotWindow", tag="Interrupted", cause=cause, trace_id="tid-unary", span_id="u1", parent_span_id="u0", end_ns=self._ns(400.2)),
                _make_span("ws.rpc.orchestration.getThreadSnapshot", tag="Interrupted", cause=cause, trace_id="tid-unary", span_id="u0", parent_span_id=None, end_ns=self._ns(400.3), attributes={"rpc.transport": "websocket"}),
                # Orphan sqlite interrupt (no subscribe root)
                _make_span("sqlite", tag="Interrupted", cause=cause, trace_id="tid-orphan", span_id="o1", parent_span_id=None, end_ns=self._ns(401.0)),
                # Non-websocket subscribe span (rpc.transport="http") must NOT suppress children
                _make_span("sqlite", tag="Interrupted", cause=cause, trace_id="tid-http", span_id="h1", parent_span_id="h0", end_ns=self._ns(402.0)),
                _make_span("ws.rpc.orchestration.subscribeThread", tag="Interrupted", cause=cause, trace_id="tid-http", span_id="h0", parent_span_id=None, end_ns=self._ns(402.1), attributes={"rpc.transport": "http"}),
                # Non-root ws.rpc.*subscribe* span (parentSpanId != None) must NOT suppress children
                _make_span("sqlite", tag="Interrupted", cause=cause, trace_id="tid-nonroot", span_id="nr1", parent_span_id="nr0", end_ns=self._ns(402.5)),
                _make_span("ws.rpc.orchestration.subscribeThread", tag="Interrupted", cause=cause, trace_id="tid-nonroot", span_id="nr0", parent_span_id="some-parent", end_ns=self._ns(402.6), attributes={"rpc.transport": "websocket"}),
                # Non-standard interrupt cause under a real ws subscribe root must NOT be suppressed
                _make_span("sqlite", tag="Interrupted", cause="CustomShutdownInterrupt: forced", trace_id="tid-custom", span_id="c1", parent_span_id="c0", end_ns=self._ns(403.0)),
                _make_span("ws.rpc.orchestration.subscribeThread", tag="Interrupted", cause=cause, trace_id="tid-custom", span_id="c0", parent_span_id=None, end_ns=self._ns(403.1), attributes={"rpc.transport": "websocket"}),
            ],
        )
        res = self._run_check_traces()
        self.assertEqual(res.status, "WARN")
        # Clean unary ws.rpc.* root + its clean descendants suppressed;
        # remaining: 1 orphan sqlite + 1 http subscribeThread + 1 http child sqlite
        # + 1 non-root subscribeThread + 1 non-root child sqlite + 1 custom-cause child sqlite = 6
        self.assertIn("6 non-success/warning span(s)", res.summary)
        joined = "\n".join(res.details)
        self.assertNotIn("ws.rpc.orchestration.getThreadSnapshot", joined)
        self.assertNotIn("OrchestratorV2.getThreadSnapshotWindow", joined)
        self.assertIn("4x server.trace.ndjson: Interrupted sqlite", joined)
        self.assertIn("2x server.trace.ndjson: Interrupted ws.rpc.orchestration.subscribeThread", joined)

    def test_failure_or_die_in_subscribe_trace_never_suppressed_nor_sibling_interrupts(self) -> None:
        cause = "InterruptError: All fibers interrupted without error"
        self._write_trace(
            "server.trace.ndjson",
            [
                # Failure in trace + sibling Interrupted in same subscribeThread trace
                _make_span("sqlite", tag="Failure", cause="SqliteError: database disk image is malformed", trace_id="tid-fail", span_id="f2", parent_span_id="f1", end_ns=self._ns(500.1)),
                _make_span("ProjectionStore.readProjection", tag="Interrupted", cause=cause, trace_id="tid-fail", span_id="f1", parent_span_id="f0", end_ns=self._ns(500.2)),
                _make_span("ws.rpc.orchestration.subscribeThread", tag="Interrupted", cause=cause, trace_id="tid-fail", span_id="f0", parent_span_id=None, end_ns=self._ns(500.3), attributes={"rpc.transport": "websocket"}),
                # Die in trace + sibling Interrupted
                _make_span("OrchestratorV2.getThreadSnapshotWindow", tag="Die", cause="TypeError: cannot read properties of undefined", trace_id="tid-die", span_id="d2", parent_span_id="d1", end_ns=self._ns(501.1)),
                _make_span("ws.orchestrationV2.subscribeThread", tag="Interrupted", cause=cause, trace_id="tid-die", span_id="d1", parent_span_id="d0", end_ns=self._ns(501.2)),
                _make_span("ws.rpc.orchestration.subscribeThread", tag="Interrupted", cause=cause, trace_id="tid-die", span_id="d0", parent_span_id=None, end_ns=self._ns(501.3), attributes={"rpc.transport": "websocket"}),
            ],
        )
        res = self._run_check_traces()
        self.assertEqual(res.status, "WARN")
        # All 6 spans (including both subscribeThread roots in failing traces) MUST be reported.
        self.assertIn("6 non-success/warning span(s)", res.summary)
        joined = "\n".join(res.details)
        self.assertIn("Failure sqlite", joined)
        self.assertIn("Interrupted ProjectionStore.readProjection", joined)
        self.assertIn("Die OrchestratorV2.getThreadSnapshotWindow", joined)
        self.assertIn("Interrupted ws.orchestrationV2.subscribeThread", joined)
        self.assertIn("2x server.trace.ndjson: Interrupted ws.rpc.orchestration.subscribeThread", joined)

    def test_cold_start_pi_rpc_child_suppressed_only_within_cold_window_and_clean_branch(self) -> None:
        cause = "InterruptError: All fibers interrupted without error"
        # Shared provider-startup trace has an unrelated OpenCode Failure in another branch (just like live boot!).
        self._write_trace(
            "server.trace.ndjson",
            [
                _make_span("PiRpc.request", tag="Interrupted", cause=cause, trace_id="tid-boot", span_id="pi-child", parent_span_id="pi-root", end_ns=self._ns(25.7)),
                _make_span("PiProviderStatus.discoverPiTextGenerationModelSlugs", tag="Interrupted", cause=cause, trace_id="tid-boot", span_id="pi-root", parent_span_id="top", end_ns=self._ns(25.8)),
                _make_span("OpenCodeRuntime.loadOpenCode2DirectoryCatalog", tag="Failure", cause="OpenCodeRuntimeError: ", trace_id="tid-boot", span_id="oc-fail", parent_span_id="top", end_ns=self._ns(32.5)),
            ],
        )
        res = self._run_check_traces()
        self.assertEqual(res.status, "PASS", f"Expected PASS, got {res}")

        # Now add post-cold-start PiRpc.request (+120s), orphan PiRpc.request (+20s), and PiRpc.request under a branch with a sibling Failure (+20s)
        self._write_trace(
            "server.trace.ndjson",
            [
                # Post-cold-start -> MUST WARN (both child and parent)
                _make_span("PiRpc.request", tag="Interrupted", cause=cause, trace_id="tid-late", span_id="l2", parent_span_id="l1", end_ns=self._ns(120.0)),
                _make_span("PiProviderStatus.discoverPiTextGenerationModelSlugs", tag="Interrupted", cause=cause, trace_id="tid-late", span_id="l1", parent_span_id=None, end_ns=self._ns(120.1)),
                # Cold-start orphan PiRpc.request (no PiProviderStatus ancestor) -> MUST WARN
                _make_span("PiRpc.request", tag="Interrupted", cause=cause, trace_id="tid-orph", span_id="p0", parent_span_id=None, end_ns=self._ns(20.0)),
                # Cold-start PiProviderStatus branch with a real Failure child -> sibling PiRpc.request MUST NOT be suppressed
                _make_span("PiRpc.request", tag="Interrupted", cause=cause, trace_id="tid-errbranch", span_id="eb-c1", parent_span_id="eb-root", end_ns=self._ns(22.0)),
                _make_span("PiRpc.decode", tag="Failure", cause="ParseError: bad json", trace_id="tid-errbranch", span_id="eb-c2", parent_span_id="eb-root", end_ns=self._ns(22.0)),
                _make_span("PiProviderStatus.discoverPiTextGenerationModelSlugs", tag="Interrupted", cause=cause, trace_id="tid-errbranch", span_id="eb-root", parent_span_id=None, end_ns=self._ns(22.1)),
            ],
        )
        res2 = self._run_check_traces()
        self.assertEqual(res2.status, "WARN")
        # 2 late + 1 orphan + 2 error-branch (PiRpc.request + PiRpc.decode) = 5
        self.assertIn("5 non-success/warning span(s)", res2.summary)

    def test_cold_start_github_creds_caller_cascade_and_non_suppression(self) -> None:
        gh_msg = "GitHubCliTimeoutError: The GitHub CLI did not hand over a credential for github.com within 10 seconds."
        pr_msg = "PullRequestOperationError: Pull request operation summary failed: The GitHub CLI did not hand over a credential for github.com within 10 seconds."
        self._write_trace(
            "server.trace.ndjson",
            [
                # Trace A: ThreadSettlementServiceV2 with bare GitHubFailure ancestor
                _make_span("GitHubCredentials.get", tag="Failure", cause=gh_msg, trace_id="tid-gh-a", span_id="a1", parent_span_id="a2", end_ns=self._ns(26.7)),
                _make_span("GitHubRest.credential", tag="Failure", cause=gh_msg, trace_id="tid-gh-a", span_id="a2", parent_span_id="a3", end_ns=self._ns(26.7)),
                _make_span("GitHubSourceControlProvider.listByHead", tag="Failure", cause="GitHubFailure: ", trace_id="tid-gh-a", span_id="a3", parent_span_id="a4", end_ns=self._ns(26.7)),
                _make_span("branchPullRequest", tag="Failure", cause=f"SourceControlProviderError: {gh_msg}", trace_id="tid-gh-a", span_id="a4", parent_span_id=None, end_ns=self._ns(26.7)),
                # Trace B: PullRequestSyncReactor with single-flight peer group carrying timeout message
                _make_span("VcsProcess.spawn", tag="Failure", cause="VcsProcessTimeoutError: VCS process timed out in GitHubCredentials.get: gh after 10000ms", trace_id="tid-gh-b", span_id="b0", parent_span_id="b1", end_ns=self._ns(26.6)),
                _make_span("GitHubCredentials.lookup", tag="Failure", cause=gh_msg, trace_id="tid-gh-b", span_id="b1", parent_span_id="b2", end_ns=self._ns(26.6)),
                _make_span("PullRequestReadCache.get", tag="Failure", cause=pr_msg, trace_id="tid-gh-b", span_id="b-peer", parent_span_id="b-sweep", end_ns=self._ns(26.7)),
                _make_span("PullRequestSyncReactor.syncGroup", tag="Failure", cause=pr_msg, trace_id="tid-gh-b", span_id="b-peer2", parent_span_id="b-sweep", end_ns=self._ns(26.7)),
                # Later clean recovery
                _make_span("GitHubCredentials.get", tag="Success", trace_id="tid-gh-ok", span_id="ok1", end_ns=self._ns(90.0)),
            ],
        )
        res = self._run_check_traces()
        self.assertEqual(res.status, "PASS", f"Expected PASS, got {res}")
        self.assertTrue(any("8 GitHubCredentials.get timeout span(s) subsequently recovered" in d for d in res.details))

        # Now test: (1) unrelated Failure in same trace NOT suppressed, (2) post-cold-start activeAccount timeout NOT suppressed
        self._write_trace(
            "server.trace.ndjson",
            [
                _make_span("GitHubCredentials.get", tag="Failure", cause=gh_msg, trace_id="tid-gh-b", span_id="b1", parent_span_id="b2", end_ns=self._ns(26.6)),
                _make_span("PullRequestSyncReactor.unrelated", tag="Failure", cause="SqliteError: constraint failed", trace_id="tid-gh-b", span_id="b-unrel", parent_span_id="b-root", end_ns=self._ns(26.7)),
                _make_span("VcsProcess.spawn", tag="Failure", cause="VcsProcessTimeoutError: VCS process timed out in GitHubCredentials.activeAccount: gh after 3000ms", trace_id="tid-late-gh", span_id="lg1", end_ns=self._ns(300.0)),
                _make_span("GitHubCredentials.get", tag="Success", trace_id="tid-gh-ok", span_id="ok1", end_ns=self._ns(90.0)),
            ],
        )
        res2 = self._run_check_traces()
        self.assertEqual(res2.status, "WARN")
        self.assertIn("2 non-success/warning span(s)", res2.summary)

        # Without subsequent recovery, cold-start GitHubCredentials timeouts MUST NOT be suppressed
        self._write_trace(
            "server.trace.ndjson",
            [
                _make_span("GitHubCredentials.get", tag="Failure", cause=gh_msg, trace_id="tid-norec", span_id="n1", parent_span_id="n2", end_ns=self._ns(26.6)),
                _make_span("GitHubRest.credential", tag="Failure", cause=gh_msg, trace_id="tid-norec", span_id="n2", parent_span_id=None, end_ns=self._ns(26.6)),
            ],
        )
        res3 = self._run_check_traces()
        self.assertEqual(res3.status, "WARN")
        self.assertIn("2 non-success/warning span(s)", res3.summary)

    def test_cold_start_git_manager_pr_lookup_and_post_cold_opencode(self) -> None:
        git_to = "GitCommandError: Git command failed in GitManager.branchPullRequest.remotes (/repo): Git command timed out."
        self._write_trace(
            "server.trace.ndjson",
            [
                # Cold-start <=90s GitManager PR lookup timeouts -> suppressed
                _make_span("GitManager.branchPullRequest.remotes", tag="Failure", cause=git_to, trace_id="tid-git", span_id="g1", end_ns=self._ns(12.7)),
                _make_span("GitManager.rememberPrLookupGitState", tag="Failure", cause=git_to, trace_id="tid-git", span_id="g2", end_ns=self._ns(12.7)),
                _make_span("lookupBranchPullRequest", tag="Failure", cause=git_to, trace_id="tid-git", span_id="g3", end_ns=self._ns(12.7)),
                _make_span("branchPullRequest", tag="Failure", cause=git_to, trace_id="tid-git", span_id="g4", end_ns=self._ns(12.7)),
            ],
        )
        self.assertEqual(self._run_check_traces().status, "PASS")

        # Post-90s git timeout + non-timeout cold-start git error + post-cold-start OpenCode 5m refresh timeouts -> ALL MUST WARN
        self._write_trace(
            "server.trace.ndjson",
            [
                _make_span("GitManager.branchPullRequest.remotes", tag="Failure", cause=git_to, trace_id="tid-g-late", span_id="gl1", end_ns=self._ns(120.0)),
                _make_span("GitManager.branchPullRequest.remotes", tag="Failure", cause="GitCommandError: fatal: not a git repository", trace_id="tid-g-err", span_id="ge1", end_ns=self._ns(12.7)),
                _make_span("GET", tag="Interrupted", cause="InterruptError: All fibers interrupted without error\n at OpenCode2Client.usageLimits", trace_id="tid-oc-u", span_id="oc1", end_ns=self._ns(304.5), duration_ms=5002.0, attributes={"url.path": "/api/experimental/usage/limits"}),
                _make_span("GET /api/provider", tag="Interrupted", cause="InterruptError: All fibers interrupted without error\n at OpenCodeRuntime.loadOpenCode2DirectoryCatalog", trace_id="tid-oc-c", span_id="oc2", end_ns=self._ns(305.3)),
                _make_span("GET /api/model", tag="Interrupted", cause="InterruptError: All fibers interrupted without error\n at OpenCodeRuntime.loadOpenCode2DirectoryCatalog", trace_id="tid-oc-c", span_id="oc3", end_ns=self._ns(305.3)),
                _make_span("OpenCodeRuntime.loadOpenCode2DirectoryCatalog", tag="Failure", cause="OpenCodeRuntimeError: ", trace_id="tid-oc-c", span_id="oc4", end_ns=self._ns(305.3)),
            ],
        )
        res = self._run_check_traces()
        self.assertEqual(res.status, "WARN")
        self.assertIn("6 non-success/warning span(s)", res.summary)

    def test_has_ancestor_in_handles_cycles_safely(self) -> None:
        parents = {("t1", "a"): "b", ("t1", "b"): "a"}
        self.assertIsNone(t3v._has_ancestor_in("t1", "a", parents, {("t1", "root")}))

    def test_wave4_unrelated_vcs_timeout_not_suppressed_by_sibling_github_creds_recovery(self) -> None:
        gh_msg = "GitHubCliTimeoutError: The GitHub CLI did not hand over a credential for github.com within 10 seconds."
        self._write_trace(
            "server.trace.ndjson",
            [
                # Real cold-start GitHubCredentials timeout + its ancestor (suppressed upon recovery)
                _make_span("GitHubCredentials.get", tag="Failure", cause=gh_msg, trace_id="tid-shared", span_id="gh1", parent_span_id="gh-anc", end_ns=self._ns(20.0)),
                _make_span("GitHubRest.credential", tag="Failure", cause="GitHubFailure: ", trace_id="tid-shared", span_id="gh-anc", parent_span_id="root-op", end_ns=self._ns(20.1)),
                # Sibling in the SAME trace with a generic VcsProcessTimeoutError (NOT ancestor, NOT GitHubCliTimeoutError)
                _make_span(
                    "VcsProcess.spawn",
                    tag="Failure",
                    cause="VcsProcessTimeoutError: VCS process timed out in GitVcsDriver.fetch: git after 10000ms",
                    trace_id="tid-shared",
                    span_id="sib-vcs",
                    parent_span_id="root-op",
                    end_ns=self._ns(20.2),
                ),
                # Clean subsequent GitHubCredentials.get recovery in another trace
                _make_span("GitHubCredentials.get", tag="Success", trace_id="tid-gh-rec", span_id="rec1", end_ns=self._ns(80.0)),
            ],
        )
        res = self._run_check_traces()
        self.assertEqual(res.status, "WARN")
        self.assertIn("1 non-success/warning span(s)", res.summary)
        joined = "\n".join(res.details)
        self.assertIn("1x server.trace.ndjson: Failure VcsProcess.spawn", joined)
        self.assertIn("GitVcsDriver.fetch", joined)
        self.assertTrue(any("2 GitHubCredentials.get timeout span(s) subsequently recovered" in d for d in res.details))

    def test_wave4_traceless_gh_creds_success_rejected_and_zero_span_explicit(self) -> None:
        gh_msg = "GitHubCliTimeoutError: The GitHub CLI did not hand over a credential for github.com within 10 seconds."
        # 1. Traceless GitHubCredentials.get Success (empty traceId) MUST NOT count as recovery
        self._write_trace(
            "server.trace.ndjson",
            [
                _make_span("GitHubCredentials.get", tag="Failure", cause=gh_msg, trace_id="tid-gh-fail", span_id="f1", end_ns=self._ns(15.0)),
                _make_span("GitHubCredentials.get", tag="Success", trace_id="", span_id="s-notrace", end_ns=self._ns(85.0)),
            ],
        )
        res = self._run_check_traces()
        self.assertEqual(res.status, "WARN")
        self.assertIn("1 non-success/warning span(s)", res.summary)
        self.assertFalse(any("subsequently recovered" in d for d in res.details))

        # 2. Explicit 0-span message when logs contain only pre-startup spans (or no files)
        self._write_trace(
            "server.trace.ndjson",
            [
                _make_span("ws.rpc.ping", tag="Success", trace_id="tid-old", span_id="old1", end_ns=self._ns(-30.0)),
            ],
        )
        res_pre = self._run_check_traces()
        self.assertEqual(res_pre.status, "PASS")
        self.assertIn("0 trace spans found", res_pre.summary)
        self.assertTrue(any("0 trace spans found since startup" in d for d in res_pre.details))

        (self.logs_dir / "server.trace.ndjson").unlink()
        res_empty = self._run_check_traces()
        self.assertEqual(res_empty.status, "PASS")
        self.assertIn("0 trace spans found", res_empty.summary)
        self.assertTrue(any("0 trace spans found since startup" in d for d in res_empty.details))

    def test_wave4_grouped_failure_counts_and_non_subscribe_ws_rpc_root_rules(self) -> None:
        cause = "InterruptError: All fibers interrupted without error"
        # 1. Cleanly cancelled non-subscribe ws.rpc.* root AND its clean child tree suppressed,
        #    plus edge cases where ws.rpc.* root MUST NOT be suppressed (http transport, non-root,
        #    custom interrupt cause, or trace containing a Failure/Die).
        self._write_trace(
            "server.trace.ndjson",
            [
                # Suppressed root + clean child tree
                _make_span("ws.rpc.project.list", tag="Interrupted", cause=cause, trace_id="t-clean", span_id="r0", parent_span_id=None, end_ns=self._ns(200.1), attributes={"rpc.transport": "websocket"}),
                _make_span("ProjectStore.list", tag="Interrupted", cause=cause, trace_id="t-clean", span_id="c0", parent_span_id="r0", end_ns=self._ns(200.0)),
                # Non-websocket transport -> NOT suppressed
                _make_span("ws.rpc.project.http", tag="Interrupted", cause=cause, trace_id="t-http", span_id="rh", parent_span_id=None, end_ns=self._ns(201.0), attributes={"rpc.transport": "http"}),
                # Non-root (has parentSpanId) -> NOT suppressed
                _make_span("ws.rpc.project.nested", tag="Interrupted", cause=cause, trace_id="t-nested", span_id="rn", parent_span_id="outer", end_ns=self._ns(202.0), attributes={"rpc.transport": "websocket"}),
                # Trace with Failure -> root Interrupted MUST NOT be suppressed
                _make_span("ws.rpc.project.withFail", tag="Interrupted", cause=cause, trace_id="t-withfail", span_id="rf", parent_span_id=None, end_ns=self._ns(203.1), attributes={"rpc.transport": "websocket"}),
                _make_span("sqlite", tag="Failure", cause="SqliteError: locked", trace_id="t-withfail", span_id="cf", parent_span_id="rf", end_ns=self._ns(203.0)),
            ],
        )
        res = self._run_check_traces()
        self.assertEqual(res.status, "WARN")
        self.assertIn("4 non-success/warning span(s)", res.summary)
        joined = "\n".join(res.details)
        self.assertNotIn("ws.rpc.project.list", joined)
        self.assertNotIn("ProjectStore.list", joined)
        self.assertIn("1x server.trace.ndjson: Interrupted ws.rpc.project.http", joined)
        self.assertIn("1x server.trace.ndjson: Interrupted ws.rpc.project.nested", joined)
        self.assertIn("1x server.trace.ndjson: Interrupted ws.rpc.project.withFail", joined)
        self.assertIn("1x server.trace.ndjson: Failure sqlite", joined)

        # 2. Grouped (tag, span_name) counts sorted descending + >20 groups overflow summary
        lines: list[str] = []
        # 3x Failure alpha, 2x Failure beta, plus 20 more distinct 1x groups => 22 groups total (25 spans)
        for i in range(3):
            lines.append(_make_span("alpha.op", tag="Failure", cause=f"ErrA #{i}", trace_id=f"ta-{i}", span_id=f"sa-{i}", end_ns=self._ns(300.0 + i)))
        for i in range(2):
            lines.append(_make_span("beta.op", tag="Failure", cause=f"ErrB #{i}", trace_id=f"tb-{i}", span_id=f"sb-{i}", end_ns=self._ns(310.0 + i)))
        for i in range(20):
            lines.append(_make_span(f"extra.op.{i:02d}", tag="Failure", cause=f"ErrE {i}", trace_id=f"te-{i}", span_id=f"se-{i}", end_ns=self._ns(320.0 + i)))
        self._write_trace("server.trace.ndjson", lines)
        res_grp = self._run_check_traces()
        self.assertEqual(res_grp.status, "WARN")
        self.assertIn("25 non-success/warning span(s)", res_grp.summary)
        self.assertTrue(res_grp.details[0].startswith("3x server.trace.ndjson: Failure alpha.op"))
        self.assertTrue(res_grp.details[1].startswith("2x server.trace.ndjson: Failure beta.op"))
        self.assertIn("... and 2 more failure group(s) (2 span(s))", res_grp.details)

    def test_opencode_cold_start_81s_timeout_and_paired_401_recovery(self) -> None:
        tid = "tid-oc-cold-boot"
        timeout_cause = (
            "InterruptError: All fibers interrupted without error\n"
            "    at GET\n"
            "    at OpenCode2Client.usageLimits"
        )
        zen_401_cause = "HttpClientError: StatusCode error (401 GET https://opencode.ai/zen/go/v1/usage)"
        self._write_trace(
            "server.trace.ndjson",
            [
                # +81.6s is past generic cold_end_ns (75s with max_probe_s=60s),
                # but within opencode_cold_end_ns (60 + 40 = 100s).
                _make_span(
                    "GET",
                    tag="Interrupted",
                    cause=timeout_cause,
                    trace_id=tid,
                    span_id="oc-to-1",
                    end_ns=self._ns(81.6),
                    duration_ms=20000.0,
                    attributes={"url.path": "/api/experimental/usage/limits"},
                ),
                # Paired fallback 401 in the exact same traceId right after the timeout.
                _make_span(
                    "GET",
                    tag="Failure",
                    cause=zen_401_cause,
                    trace_id=tid,
                    span_id="oc-401-1",
                    end_ns=self._ns(82.0),
                    attributes={"url.path": "/zen/go/v1/usage", "http.response.status_code": 401},
                ),
                # Subsequent usage recovery at +296.6s.
                _make_span(
                    "GET",
                    tag="Success",
                    trace_id="tid-oc-rec",
                    span_id="oc-rec-1",
                    end_ns=self._ns(296.6),
                    attributes={"url.path": "/api/experimental/usage/limits", "http.response.status_code": 200},
                ),
            ],
        )
        res = self._run_check_traces(max_probe_s=60.0)
        self.assertEqual(res.status, "PASS", f"Expected PASS, got {res}")
        self.assertIn("2 cold-start note(s)", res.summary)
        joined = "\n".join(res.details)
        self.assertIn("1 caught OpenCode usage timeout(s) (probeFailed) subsequently recovered", joined)
        self.assertIn("1 paired OpenCode Zen fallback 401 span(s) subsequently recovered", joined)

    def test_opencode_standalone_unrecovered_and_late_401_never_suppressed(self) -> None:
        timeout_cause = (
            "InterruptError: All fibers interrupted without error\n"
            "    at GET\n"
            "    at OpenCode2Client.usageLimits"
        )
        zen_401_cause = "HttpClientError: StatusCode error (401 GET https://opencode.ai/zen/go/v1/usage)"

        # 1. Standalone 401 in a DIFFERENT traceId -> MUST WARN even when another trace recovered.
        self._write_trace(
            "server.trace.ndjson",
            [
                _make_span("GET", tag="Interrupted", cause=timeout_cause, trace_id="tid-boot", span_id="t1", end_ns=self._ns(81.6), duration_ms=20000.0, attributes={"url.path": "/api/experimental/usage/limits"}),
                _make_span("GET", tag="Failure", cause=zen_401_cause, trace_id="tid-standalone", span_id="f1", end_ns=self._ns(82.0)),
                _make_span("GET", tag="Success", trace_id="tid-rec", span_id="r1", end_ns=self._ns(296.6), attributes={"url.path": "/api/experimental/usage/limits", "http.response.status_code": 200}),
            ],
        )
        res1 = self._run_check_traces(max_probe_s=60.0)
        self.assertEqual(res1.status, "WARN")
        self.assertIn("1 non-success/warning span(s)", res1.summary)
        self.assertTrue(any("Failure GET" in d and "401 GET https://opencode.ai/zen/go/v1/usage" in d for d in res1.details))

        # 2. Paired 401 WITHOUT recovery -> BOTH timeout and 401 MUST WARN.
        self._write_trace(
            "server.trace.ndjson",
            [
                _make_span("GET", tag="Interrupted", cause=timeout_cause, trace_id="tid-norec", span_id="t1", end_ns=self._ns(81.6), duration_ms=20000.0, attributes={"url.path": "/api/experimental/usage/limits"}),
                _make_span("GET", tag="Failure", cause=zen_401_cause, trace_id="tid-norec", span_id="f1", end_ns=self._ns(82.0)),
            ],
        )
        res2 = self._run_check_traces(max_probe_s=60.0)
        self.assertEqual(res2.status, "WARN")
        self.assertIn("2 non-success/warning span(s)", res2.summary)

        # 3. Recovery timestamp BEFORE the 401 (81.8s < 82.0s) -> 401 MUST NOT be suppressed.
        self._write_trace(
            "server.trace.ndjson",
            [
                _make_span("GET", tag="Interrupted", cause=timeout_cause, trace_id="tid-earlyrec", span_id="t1", end_ns=self._ns(81.6), duration_ms=20000.0, attributes={"url.path": "/api/experimental/usage/limits"}),
                _make_span("GET", tag="Success", trace_id="tid-rec", span_id="r1", end_ns=self._ns(81.8), attributes={"url.path": "/api/experimental/usage/limits", "http.response.status_code": 200}),
                _make_span("GET", tag="Failure", cause=zen_401_cause, trace_id="tid-earlyrec", span_id="f1", end_ns=self._ns(82.0)),
            ],
        )
        res3 = self._run_check_traces(max_probe_s=60.0)
        self.assertEqual(res3.status, "WARN")
        self.assertIn("1 non-success/warning span(s)", res3.summary)
        self.assertTrue(any("401 GET https://opencode.ai/zen/go/v1/usage" in d for d in res3.details))

        # 4. Late unrelated 401 (+250s) reusing the same startup traceId -> MUST NOT be suppressed.
        self._write_trace(
            "server.trace.ndjson",
            [
                _make_span("GET", tag="Interrupted", cause=timeout_cause, trace_id="tid-shared", span_id="t1", end_ns=self._ns(81.6), duration_ms=20000.0, attributes={"url.path": "/api/experimental/usage/limits"}),
                _make_span("GET", tag="Failure", cause=zen_401_cause, trace_id="tid-shared", span_id="f-late", end_ns=self._ns(250.0)),
                _make_span("GET", tag="Success", trace_id="tid-rec", span_id="r1", end_ns=self._ns(296.6), attributes={"url.path": "/api/experimental/usage/limits", "http.response.status_code": 200}),
            ],
        )
        res4 = self._run_check_traces(max_probe_s=60.0)
        self.assertEqual(res4.status, "WARN")
        self.assertIn("1 non-success/warning span(s)", res4.summary)
        self.assertTrue(any("401 GET https://opencode.ai/zen/go/v1/usage" in d for d in res4.details))

        # 5. Timeout outside opencode_cold_end_ns (+105s > 100s) + paired 401 -> NEITHER suppressed.
        self._write_trace(
            "server.trace.ndjson",
            [
                _make_span("GET", tag="Interrupted", cause=timeout_cause, trace_id="tid-past", span_id="t1", end_ns=self._ns(105.0), duration_ms=20000.0, attributes={"url.path": "/api/experimental/usage/limits"}),
                _make_span("GET", tag="Failure", cause=zen_401_cause, trace_id="tid-past", span_id="f1", end_ns=self._ns(105.4)),
                _make_span("GET", tag="Success", trace_id="tid-rec", span_id="r1", end_ns=self._ns(296.6), attributes={"url.path": "/api/experimental/usage/limits", "http.response.status_code": 200}),
            ],
        )
        res5 = self._run_check_traces(max_probe_s=60.0)
        self.assertEqual(res5.status, "WARN")
        self.assertIn("2 non-success/warning span(s)", res5.summary)

    def test_ws_rpc_cancelled_child_tree_and_subscribe_zero_failure_enforcement(self) -> None:
        cause = "InterruptError: All fibers interrupted without error"
        # 1. Clean cancelled ws.rpc.orchestration.getThreadFamily + multi-level child tree -> PASS.
        self._write_trace(
            "server.trace.ndjson",
            [
                _make_span("sqlite", tag="Interrupted", cause=cause, trace_id="t-fam", span_id="s6", parent_span_id="s5", end_ns=self._ns(936.58)),
                _make_span("ProjectionStore.readShellSnapshotRows", tag="Interrupted", cause=cause, trace_id="t-fam", span_id="s5", parent_span_id="s4", end_ns=self._ns(936.58)),
                _make_span("OrchestratorV2.readShellSnapshot", tag="Interrupted", cause=cause, trace_id="t-fam", span_id="s4", parent_span_id="s3", end_ns=self._ns(936.58)),
                _make_span("sql.transaction", tag="Interrupted", cause=cause, trace_id="t-fam", span_id="s3", parent_span_id="s2", end_ns=self._ns(936.73)),
                _make_span("ShellStream.loadShellSnapshotParts", tag="Interrupted", cause=cause, trace_id="t-fam", span_id="s2", parent_span_id="s1", end_ns=self._ns(936.73)),
                _make_span("ws.orchestrationV2.readOmittableShellRows", tag="Interrupted", cause=cause, trace_id="t-fam", span_id="s1", parent_span_id="s0", end_ns=self._ns(936.73)),
                _make_span("ws.rpc.orchestration.getThreadFamily", tag="Interrupted", cause=cause, trace_id="t-fam", span_id="s0", parent_span_id=None, end_ns=self._ns(936.73), attributes={"rpc.transport": "websocket"}),
                # Clean ws.rpc.subscribeVcsStatus and ws.rpc.subscribeAuthAccess roots -> also PASS.
                _make_span("ws.rpc.subscribeVcsStatus", tag="Interrupted", cause=cause, trace_id="t-sub-vcs", span_id="sv0", parent_span_id=None, end_ns=self._ns(940.0), attributes={"rpc.transport": "websocket"}),
                _make_span("ws.rpc.subscribeAuthAccess", tag="Interrupted", cause=cause, trace_id="t-sub-auth", span_id="sa0", parent_span_id=None, end_ns=self._ns(941.0), attributes={"rpc.transport": "websocket"}),
            ],
        )
        res_clean = self._run_check_traces()
        self.assertEqual(res_clean.status, "PASS", f"Expected PASS, got {res_clean}")
        self.assertEqual(res_clean.details, [])

        # 2. Failure in trace -> NEITHER ws.rpc.* root NOR child tree NOR subscribeVcsStatus root suppressed.
        self._write_trace(
            "server.trace.ndjson",
            [
                _make_span("sqlite", tag="Failure", cause="SqliteError: busy", trace_id="t-fam-fail", span_id="f2", parent_span_id="f1", end_ns=self._ns(950.0)),
                _make_span("ShellStream.loadShellSnapshotParts", tag="Interrupted", cause=cause, trace_id="t-fam-fail", span_id="f1", parent_span_id="f0", end_ns=self._ns(950.1)),
                _make_span("ws.rpc.orchestration.getThreadFamily", tag="Interrupted", cause=cause, trace_id="t-fam-fail", span_id="f0", parent_span_id=None, end_ns=self._ns(950.2), attributes={"rpc.transport": "websocket"}),
                # Subscribe root with Vcs in name in a failing trace MUST NOT be swallowed by BENIGN_SPAN_FRAGMENTS.
                _make_span("VcsStatus.load", tag="Failure", cause="VcsError: failed", trace_id="t-sub-vcs-fail", span_id="vf1", parent_span_id="vf0", end_ns=self._ns(951.0)),
                _make_span("ws.rpc.subscribeVcsStatus", tag="Interrupted", cause=cause, trace_id="t-sub-vcs-fail", span_id="vf0", parent_span_id=None, end_ns=self._ns(951.1), attributes={"rpc.transport": "websocket"}),
                # Subscribe root with non-clean interrupt cause -> MUST NOT be suppressed.
                _make_span("ws.rpc.subscribeAuthAccess", tag="Interrupted", cause="CustomInterrupt: forced", trace_id="t-sub-custom", span_id="sc0", parent_span_id=None, end_ns=self._ns(952.0), attributes={"rpc.transport": "websocket"}),
            ],
        )
        res_fail = self._run_check_traces()
        self.assertEqual(res_fail.status, "WARN")
        self.assertIn("6 non-success/warning span(s)", res_fail.summary)
        joined = "\n".join(res_fail.details)
        self.assertIn("Interrupted ShellStream.loadShellSnapshotParts", joined)
        self.assertIn("Interrupted ws.rpc.orchestration.getThreadFamily", joined)
        self.assertIn("Interrupted ws.rpc.subscribeVcsStatus", joined)
        self.assertIn("Interrupted ws.rpc.subscribeAuthAccess", joined)

    def test_nul_corrupted_and_leading_garbage_trace_lines_recovered_and_counted(self) -> None:
        # 1. Leading NUL bytes before a valid Success span -> recovered with hygiene note, PASS.
        nul_success = ("\x00" * 256) + _make_span(
            "readManagedPolicyFile", tag="Success", trace_id="tid-nul-ok", span_id="ns1", end_ns=self._ns(15.0)
        )
        self._write_trace("server.trace.ndjson", [nul_success])
        res_ok = self._run_check_traces()
        self.assertEqual(res_ok.status, "PASS", f"Expected PASS, got {res_ok}")
        self.assertIn("1 note(s)", res_ok.summary)
        self.assertTrue(
            any("Trace hygiene note (server.trace.ndjson): recovered 1 NUL-prefixed line(s)" in d for d in res_ok.details)
        )

        # 2. Mix of leading NUL + garbage + valid Failure span, pure NUL line, and truncated nested dict.
        nul_garbage_failure = (
            '\x00\x00trunc_tail"}\x00\x00garbage'
            + _make_span("RealOp.fail", tag="Failure", cause="BoomError: recovered", trace_id="tid-nul-fail", span_id="nf1", end_ns=self._ns(200.0))
        )
        pure_nuls = "\x00" * 64
        truncated_nested = '\x00\x00broken","exit":{"_tag":"Success"}'
        self._write_trace(
            "server.trace.ndjson",
            [nul_success, nul_garbage_failure, pure_nuls, truncated_nested],
        )
        res_mix = self._run_check_traces()
        self.assertEqual(res_mix.status, "WARN")
        self.assertIn("1 non-success/warning span(s)", res_mix.summary)
        joined = "\n".join(res_mix.details)
        self.assertIn("1x server.trace.ndjson: Failure RealOp.fail (BoomError: recovered)", joined)
        self.assertIn(
            "Trace hygiene note (server.trace.ndjson): recovered 2 NUL-prefixed line(s), skipped 2 corrupt/malformed line(s)",
            joined,
        )

    def test_malformed_and_wrong_shape_json_lines_never_abort_traces_or_stalls(self) -> None:
        self._write_trace(
            "server.trace.ndjson",
            [
                "[1, 2, 3]",
                '"just-a-string"',
                "null",
                "42",
                '{"type":"effect-span","truncated":',
                json.dumps({"type": "effect-span", "name": "bad.ns.str", "endTimeUnixNano": "not-a-number", "exit": {"_tag": "Failure", "cause": "x"}}),
                json.dumps({"type": "effect-span", "name": "bad.ns.list", "endTimeUnixNano": ["bad"], "exit": {"_tag": "Success"}}),
                json.dumps({"type": "effect-span", "name": "bad.ns.bool", "endTimeUnixNano": True, "exit": {"_tag": "Success"}}),
                json.dumps({"type": "effect-span", "name": "bad.exit.str", "endTimeUnixNano": str(self._ns(20.0)), "exit": "Success"}),
                json.dumps({"type": "effect-span", "name": "bad.exit.list", "endTimeUnixNano": str(self._ns(21.0)), "exit": ["Failure"]}),
                json.dumps({"type": "effect-span", "name": "bad.attrs", "endTimeUnixNano": str(self._ns(22.0)), "exit": {"_tag": "Failure", "cause": "RealErr: survived bad attrs"}, "attributes": ["not", "a", "dict"], "events": "not-a-list"}),
                _make_span("GoodOp.ok", tag="Success", trace_id="tid-good", span_id="g1", end_ns=self._ns(30.0)),
            ],
        )
        self._write_trace(
            "desktop.trace.ndjson",
            [
                json.dumps({"type": "effect-span", "name": "desk.bad.events", "endTimeUnixNano": str(self._ns(25.0)), "exit": {"_tag": "Success"}, "events": "not-a-list"}),
                json.dumps({"type": "effect-span", "name": "desk.mixed.events", "endTimeUnixNano": str(self._ns(26.0)), "exit": {"_tag": "Success"}, "events": [123, {"attributes": "not-a-dict"}, {"attributes": {"effect.logLevel": "WARN", "message": ""}}]}),
            ],
        )
        stall_ts = datetime(2026, 12, 17, 3, 10, 0, tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")
        self._write_trace(
            "event-loop-stalls.ndjson",
            [
                "[1, 2]",
                "{not-json",
                json.dumps({"time": 12345, "delayMaxMs": 999}),
                ("\x00" * 32) + json.dumps({"time": stall_ts, "delayMaxMs": 275, "rssMb": 512}),
                "\x00\x00garbage" + json.dumps({"time": stall_ts, "delayMaxMs": 410, "rssMb": 520}),
            ],
        )
        res = self._run_check_traces()
        self.assertEqual(res.status, "WARN")
        joined = "\n".join(res.details)
        self.assertIn("1x server.trace.ndjson: Failure bad.attrs (RealErr: survived bad attrs)", joined)
        self.assertIn("1x desktop.trace.ndjson: WARN desk.mixed.events ()", joined)
        self.assertIn("event-loop-stalls.ndjson: 2 stall(s) since startup (max 410ms", joined)
        self.assertIn("Trace hygiene note (server.trace.ndjson): skipped 10 corrupt/malformed line(s)", joined)
        self.assertIn(
            "Trace hygiene note (event-loop-stalls.ndjson): recovered 2 NUL-prefixed line(s), skipped 3 corrupt/malformed line(s)",
            joined,
        )

    def test_open_trace_files_deduplicates_inodes_and_survives_mid_scan_rotation(self) -> None:
        # 1. Hardlinked active and .1 share the exact same (st_dev, st_ino) -> read ONCE, never doubled.
        active = self._write_trace(
            "server.trace.ndjson",
            [_make_span("Hardlinked.op", tag="Failure", cause="OnceOnlyError", trace_id="tid-hl", span_id="hl1", end_ns=self._ns(150.0))],
            mtime_offset_s=155.0,
        )
        rotated = self.logs_dir / "server.trace.ndjson.1"
        os.link(active, rotated)

        with mock.patch.object(t3v, "LOGS", self.logs_dir):
            with t3v._open_trace_files_for_session("server.trace.ndjson", self.started_at) as opened:
                self.assertEqual(len(opened), 1)
        res_dedup = self._run_check_traces()
        self.assertEqual(res_dedup.status, "WARN")
        self.assertIn("1 non-success/warning span(s)", res_dedup.summary)
        self.assertTrue(any("1x server.trace.ndjson: Failure Hardlinked.op" in d for d in res_dedup.details))

        # 2. Mid-scan rotation AFTER upfront open: handles stay pinned to original inodes.
        rotated.unlink()
        active.unlink()
        f1 = self._write_trace("server.trace.ndjson.1", ["line-from-gen1"], mtime_offset_s=100.0)
        f0 = self._write_trace("server.trace.ndjson", ["line-from-gen0"], mtime_offset_s=200.0)
        with mock.patch.object(t3v, "LOGS", self.logs_dir):
            with t3v._open_trace_files_for_session("server.trace.ndjson", self.started_at) as opened:
                self.assertEqual(len(opened), 2)
                first_text = opened[0][1].read().strip()
                # Rotate files on disk mid-scan before reading the second handle.
                f1.rename(self.logs_dir / "server.trace.ndjson.2")
                f0.rename(self.logs_dir / "server.trace.ndjson.1")
                self._write_trace("server.trace.ndjson", ["line-from-new-active"], mtime_offset_s=300.0)
                second_text = opened[1][1].read().strip()
        self.assertEqual(first_text, "line-from-gen1")
        self.assertEqual(second_text, "line-from-gen0")

        # 3. Mid-open rotation (between opening active and .1) triggers catch-up pass with 0 skipped/duplicated.
        for p in list(self.logs_dir.iterdir()):
            p.unlink()
        gen_a = self._write_trace("server.trace.ndjson.2", ["gen-A"], mtime_offset_s=50.0)
        gen_b = self._write_trace("server.trace.ndjson.1", ["gen-B"], mtime_offset_s=100.0)
        gen_c = self._write_trace("server.trace.ndjson", ["gen-C"], mtime_offset_s=150.0)
        real_open = Path.open
        rotated_once = False

        def rotating_open(path_self: Path, *args: Any, **kwargs: Any) -> Any:
            nonlocal rotated_once
            fh = real_open(path_self, *args, **kwargs)
            if not rotated_once and path_self == gen_c:
                rotated_once = True
                # Shift .2->.3, .1->.2, active->.1, and create new active gen-D right after opening gen-C.
                gen_a.rename(self.logs_dir / "server.trace.ndjson.3")
                gen_b.rename(self.logs_dir / "server.trace.ndjson.2")
                gen_c.rename(self.logs_dir / "server.trace.ndjson.1")
                self._write_trace("server.trace.ndjson", ["gen-D"], mtime_offset_s=200.0)
            return fh

        with (
            mock.patch.object(t3v, "LOGS", self.logs_dir),
            mock.patch.object(Path, "open", rotating_open),
        ):
            with t3v._open_trace_files_for_session("server.trace.ndjson", self.started_at) as opened:
                contents = [fh.read().strip() for _, fh in opened]
        self.assertEqual(contents, ["gen-A", "gen-B", "gen-C", "gen-D"])

    def test_open_trace_files_catches_rotation_between_list_and_first_open_same_paths(self) -> None:
        # 1. Rotation between initial listing and first Path.open (no vanished path, no duplicate inode in pass 1).
        for p in list(self.logs_dir.iterdir()):
            p.unlink()
        gen_a = self._write_trace("server.trace.ndjson.1", ["gen-A"], mtime_offset_s=50.0)
        gen_b = self._write_trace("server.trace.ndjson", ["gen-B"], mtime_offset_s=100.0)
        real_open = Path.open
        rotated_before_open = False

        def rotate_before_first_open(path_self: Path, *args: Any, **kwargs: Any) -> Any:
            nonlocal rotated_before_open
            if not rotated_before_open and path_self == gen_b:
                rotated_before_open = True
                gen_a.rename(self.logs_dir / "server.trace.ndjson.2")
                gen_b.rename(self.logs_dir / "server.trace.ndjson.1")
                self._write_trace("server.trace.ndjson", ["gen-C"], mtime_offset_s=150.0)
            return real_open(path_self, *args, **kwargs)

        with (
            mock.patch.object(t3v, "LOGS", self.logs_dir),
            mock.patch.object(Path, "open", rotate_before_first_open),
        ):
            with t3v._open_trace_files_for_session("server.trace.ndjson", self.started_at) as opened:
                contents = [fh.read().strip() for _, fh in opened]
        self.assertEqual(contents, ["gen-A", "gen-B", "gen-C"])

        # 2. Retention-capped rotation with the EXACT SAME path names (.1 + active):
        #    Pass 1 opens active(B) and .1(A) with zero errors/dups; then rotation unlinks .1(A),
        #    moves active(B)->.1(B), and creates new active(C) before post-open verification.
        for p in list(self.logs_dir.iterdir()):
            p.unlink()
        same_a = self._write_trace("server.trace.ndjson.1", ["same-A"], mtime_offset_s=50.0)
        same_b = self._write_trace("server.trace.ndjson", ["same-B"], mtime_offset_s=100.0)
        rotated_same_paths = False

        def rotate_same_paths_after_dot1(path_self: Path, *args: Any, **kwargs: Any) -> Any:
            nonlocal rotated_same_paths
            fh = real_open(path_self, *args, **kwargs)
            if not rotated_same_paths and path_self == same_a:
                rotated_same_paths = True
                same_a.unlink()
                same_b.rename(self.logs_dir / "server.trace.ndjson.1")
                self._write_trace("server.trace.ndjson", ["same-C"], mtime_offset_s=150.0)
            return fh

        with (
            mock.patch.object(t3v, "LOGS", self.logs_dir),
            mock.patch.object(Path, "open", rotate_same_paths_after_dot1),
        ):
            with t3v._open_trace_files_for_session("server.trace.ndjson", self.started_at) as opened:
                contents2 = [fh.read().strip() for _, fh in opened]
        self.assertEqual(contents2, ["same-A", "same-B", "same-C"])

        # 3. Double rotation after pass 1 opens active(A) preserves chronological order [A, B, C].
        for p in list(self.logs_dir.iterdir()):
            p.unlink()
        dbl_a = self._write_trace("server.trace.ndjson", ["dbl-A"], mtime_offset_s=50.0)
        double_rotated = False

        def rotate_twice_after_active(path_self: Path, *args: Any, **kwargs: Any) -> Any:
            nonlocal double_rotated
            fh = real_open(path_self, *args, **kwargs)
            if not double_rotated and path_self == dbl_a:
                double_rotated = True
                dbl_a.rename(self.logs_dir / "server.trace.ndjson.2")
                self._write_trace("server.trace.ndjson.1", ["dbl-B"], mtime_offset_s=100.0)
                self._write_trace("server.trace.ndjson", ["dbl-C"], mtime_offset_s=150.0)
            return fh

        with (
            mock.patch.object(t3v, "LOGS", self.logs_dir),
            mock.patch.object(Path, "open", rotate_twice_after_active),
        ):
            with t3v._open_trace_files_for_session("server.trace.ndjson", self.started_at) as opened:
                contents3 = [fh.read().strip() for _, fh in opened]
        self.assertEqual(contents3, ["dbl-A", "dbl-B", "dbl-C"])

    def test_opencode_pre_timeout_401_not_suppressed_vs_post_timeout_401_suppressed(self) -> None:
        timeout_cause = (
            "InterruptError: All fibers interrupted without error\n"
            "    at GET\n"
            "    at OpenCode2Client.usageLimits"
        )
        zen_401_cause = "HttpClientError: StatusCode error (401 GET https://opencode.ai/zen/go/v1/usage)"
        tid = "tid-oc-order"

        # 1. Pre-timeout 401s (+70.0s and +81.5s) on the SAME traceId MUST NOT be suppressed,
        #    while post-timeout 401 (+82.0s) within [t_ns, t_ns + 15s] IS suppressed.
        self._write_trace(
            "server.trace.ndjson",
            [
                _make_span("GET", tag="Failure", cause=zen_401_cause, trace_id=tid, span_id="pre-1", end_ns=self._ns(70.0)),
                _make_span("GET", tag="Failure", cause=zen_401_cause, trace_id=tid, span_id="pre-2", end_ns=self._ns(81.5)),
                _make_span("GET", tag="Interrupted", cause=timeout_cause, trace_id=tid, span_id="to-1", end_ns=self._ns(81.6), duration_ms=20000.0, attributes={"url.path": "/api/experimental/usage/limits"}),
                _make_span("GET", tag="Failure", cause=zen_401_cause, trace_id=tid, span_id="post-1", end_ns=self._ns(82.0)),
                _make_span("GET", tag="Success", trace_id="tid-rec", span_id="rec-1", end_ns=self._ns(296.6), attributes={"url.path": "/api/experimental/usage/limits", "http.response.status_code": 200}),
            ],
        )
        res = self._run_check_traces(max_probe_s=60.0)
        self.assertEqual(res.status, "WARN")
        self.assertIn("2 non-success/warning span(s)", res.summary)
        joined = "\n".join(res.details)
        self.assertIn("2x server.trace.ndjson: Failure GET", joined)
        self.assertIn("1 paired OpenCode Zen fallback 401 span(s) subsequently recovered", joined)

        # 2. 401 > t_ns + 15s (even when still inside opencode_cold_end_ns=100s) MUST NOT be suppressed.
        self._write_trace(
            "server.trace.ndjson",
            [
                _make_span("GET", tag="Interrupted", cause=timeout_cause, trace_id="tid-gap", span_id="to-1", end_ns=self._ns(20.0), duration_ms=20000.0, attributes={"url.path": "/api/experimental/usage/limits"}),
                _make_span("GET", tag="Failure", cause=zen_401_cause, trace_id="tid-gap", span_id="late-401", end_ns=self._ns(40.0)),
                _make_span("GET", tag="Success", trace_id="tid-rec", span_id="rec-1", end_ns=self._ns(296.6), attributes={"url.path": "/api/experimental/usage/limits", "http.response.status_code": 200}),
            ],
        )
        res_gap = self._run_check_traces(max_probe_s=60.0)
        self.assertEqual(res_gap.status, "WARN")
        self.assertIn("1 non-success/warning span(s)", res_gap.summary)

        # 3. Multiple timeouts on the same traceId: 401 following the second timeout IS suppressed.
        self._write_trace(
            "server.trace.ndjson",
            [
                _make_span("GET", tag="Interrupted", cause=timeout_cause, trace_id="tid-multi", span_id="to-1", end_ns=self._ns(20.0), duration_ms=20000.0, attributes={"url.path": "/api/experimental/usage/limits"}),
                _make_span("GET", tag="Interrupted", cause=timeout_cause, trace_id="tid-multi", span_id="to-2", end_ns=self._ns(81.6), duration_ms=20000.0, attributes={"url.path": "/api/experimental/usage/limits"}),
                _make_span("GET", tag="Failure", cause=zen_401_cause, trace_id="tid-multi", span_id="post-2", end_ns=self._ns(82.0)),
                _make_span("GET", tag="Success", trace_id="tid-rec", span_id="rec-1", end_ns=self._ns(296.6), attributes={"url.path": "/api/experimental/usage/limits", "http.response.status_code": 200}),
            ],
        )
        res_multi = self._run_check_traces(max_probe_s=60.0)
        self.assertEqual(res_multi.status, "PASS", f"Expected PASS, got {res_multi}")

    def test_fast_path_nested_success_tag_inside_failure_not_hidden(self) -> None:
        self._write_trace(
            "server.trace.ndjson",
            [
                _make_span(
                    "NestedTag.fail",
                    tag="Failure",
                    cause="RealFailure: nested _tag Success in attributes",
                    trace_id="tid-nest-1",
                    span_id="n1",
                    end_ns=self._ns(200.0),
                    attributes={"child": {"_tag": "Success"}},
                ),
                _make_span(
                    "NestedExit.fail",
                    tag="Failure",
                    cause="RealFailure: nested exit Success in attributes",
                    trace_id="tid-nest-2",
                    span_id="n2",
                    end_ns=self._ns(201.0),
                    attributes={"payload": {"exit": {"_tag": "Success"}}},
                ),
            ],
        )
        res = self._run_check_traces()
        self.assertEqual(res.status, "WARN")
        self.assertIn("2 non-success/warning span(s)", res.summary)
        joined = "\n".join(res.details)
        self.assertIn("Failure NestedTag.fail", joined)
        self.assertIn("Failure NestedExit.fail", joined)

    def test_fast_path_whitespace_and_nested_exit_bypass_blocked(self) -> None:
        ws_failure_nested_exit = (
            '{"type":"effect-span","name":"SpaceFailure.nested","traceId":"tid-ws-1","spanId":"ws1",'
            f'"endTimeUnixNano":"{self._ns(200.0)}",'
            '"exit": {"_tag": "Failure", "cause": "SpaceTagFailure"},'
            '"attributes":{"nested":{"exit":{"_tag":"Success"}}}}'
        )
        ws_die_nested_exit = (
            '{"type":"effect-span","name":"SpaceDie.nested","traceId":"tid-ws-2","spanId":"ws2",'
            f'"endTimeUnixNano":"{self._ns(201.0)}",'
            '"exit": {"_tag": "Die", "cause": "SpaceTagDie"},'
            '"attributes":{"nested":{"exit":{"_tag":"Success"}}}}'
        )
        ws_interrupted_nested_exit = (
            '{"type":"effect-span","name":"SpaceInterrupted.nested","traceId":"tid-ws-3","spanId":"ws3",'
            f'"endTimeUnixNano":"{self._ns(202.0)}",'
            '"exit": {"_tag": "Interrupted", "cause": "SpaceTagInterrupted"},'
            '"attributes":{"nested":{"exit":{"_tag":"Success"}}}}'
        )
        compact_failure_nested_exit = (
            '{"type":"effect-span","name":"CompactFailure.nested","traceId":"tid-ws-4","spanId":"ws4",'
            f'"endTimeUnixNano":"{self._ns(203.0)}",'
            '"exit":{"_tag":"Failure","cause":"CompactTagFailure"},'
            '"attributes":{"nested":{"exit":{"_tag":"Success"}}}}'
        )
        escaped_exit_ws_failure = (
            '{"type":"effect-span","name":"EscapedExit.nested","traceId":"tid-ws-5","spanId":"ws5",'
            f'"endTimeUnixNano":"{self._ns(204.0)}",'
            '"\\u0065xit": {"_tag": "Failure", "cause": "EscapedExitKey"},'
            '"attributes":{"nested":{"exit":{"_tag":"Success"}}}}'
        )
        custom_tag_nested_exit = (
            '{"type":"effect-span","name":"CustomTag.nested","traceId":"tid-ws-6","spanId":"ws6",'
            f'"endTimeUnixNano":"{self._ns(205.0)}",'
            '"exit": {"_tag": "CustomError", "cause": "UnknownTag"},'
            '"attributes":{"nested":{"exit":{"_tag":"Success"}}}}'
        )
        prefix_tag_attack = (
            '{"type":"effect-span","name":"PrefixTag.fail","traceId":"tid-ws-7","spanId":"ws7",'
            f'"endTimeUnixNano":"{self._ns(206.0)}",'
            '"exit":{"_tag":"SuccessError","cause":"PrefixAttack"}}'
        )
        desktop_ws_warn = (
            '{"type":"effect-span","name":"DesktopWarn.ws","traceId":"tid-ws-8","spanId":"ws8",'
            f'"endTimeUnixNano":"{self._ns(207.0)}",'
            '"events":[{"attributes":{"effect.logLevel": "WARN", "message": "SpaceWarnEvent"}}],'
            '"exit":{"_tag":"Success"}}'
        )

        self._write_trace(
            "server.trace.ndjson",
            [
                ws_failure_nested_exit,
                ws_die_nested_exit,
                ws_interrupted_nested_exit,
                compact_failure_nested_exit,
                escaped_exit_ws_failure,
                custom_tag_nested_exit,
                prefix_tag_attack,
            ],
        )
        self._write_trace("desktop.trace.ndjson", [desktop_ws_warn])

        res = self._run_check_traces()
        self.assertEqual(res.status, "WARN")
        self.assertIn("8 non-success/warning span(s)", res.summary)
        joined = "\n".join(res.details)
        self.assertIn("Failure SpaceFailure.nested (SpaceTagFailure)", joined)
        self.assertIn("Die SpaceDie.nested (SpaceTagDie)", joined)
        self.assertIn("Interrupted SpaceInterrupted.nested (SpaceTagInterrupted)", joined)
        self.assertIn("Failure CompactFailure.nested (CompactTagFailure)", joined)
        self.assertIn("Failure EscapedExit.nested (EscapedExitKey)", joined)
        self.assertIn("CustomError CustomTag.nested (UnknownTag)", joined)
        self.assertIn("SuccessError PrefixTag.fail (PrefixAttack)", joined)
        self.assertIn("WARN DesktopWarn.ws (SpaceWarnEvent)", joined)

    def test_fast_path_clean_effect_span_top_level_success_uses_fast_path(self) -> None:
        live_shape_clean = (
            '{"type":"effect-span","name":"CleanLive.ok","traceId":"tid-fast-1","spanId":"f1",'
            f'"endTimeUnixNano":"{self._ns(210.0)}","durationMs":0.5,'
            '"attributes":{},"events":[],"links":[],"exit":{"_tag":"Success"}}'
        )
        helper_shape_clean = _make_span(
            "CleanHelper.ok",
            tag="Success",
            trace_id="tid-fast-2",
            span_id="f2",
            end_ns=self._ns(211.0),
        )
        self._write_trace("server.trace.ndjson", [live_shape_clean, helper_shape_clean])

        with mock.patch.object(t3v, "_parse_ndjson_line", wraps=t3v._parse_ndjson_line) as parse_spy:
            res = self._run_check_traces()

        self.assertEqual(res.status, "PASS", f"Expected PASS, got {res}")
        self.assertEqual(res.summary, "0 unexpected error spans since startup")
        self.assertEqual(res.details, [])
        self.assertEqual(parse_spy.call_count, 0)

    def test_parser_and_fast_path_survive_5000_digit_ints_timestamps_and_deep_nesting(self) -> None:
        self.assertIsNone(t3v._safe_int_ns("9" * 5000))
        self.assertIsNone(t3v._safe_int_ns("1" * 31))
        self.assertEqual(t3v._safe_int_ns("1797476723000000000"), 1797476723000000000)

        huge_digits = "9" * 5000
        deep_json = ("{" * 2500) + ("}" * 2500)
        fast_path_huge_ts = (
            '{"type":"effect-span","name":"HugeTs.ok","endTimeUnixNano":"'
            + huge_digits
            + '","exit":{"_tag":"Success"}}'
        )
        huge_int_line = '{"type":"effect-span","name":"HugeInt.fail","val":' + huge_digits + ',"exit":{"_tag":"Failure","cause":"x"}}'
        nul_huge_int_line = "\x00\x00" + huge_int_line
        nul_deep_line = "\x00\x00" + deep_json

        self._write_trace(
            "server.trace.ndjson",
            [
                fast_path_huge_ts,
                huge_int_line,
                nul_huge_int_line,
                deep_json,
                nul_deep_line,
                _make_span("AfterHostile.fail", tag="Failure", cause="SurvivedHostileInputs", trace_id="tid-surv", span_id="s1", end_ns=self._ns(250.0)),
            ],
        )
        stall_ts = datetime(2026, 12, 17, 3, 12, 0, tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")
        self._write_trace(
            "event-loop-stalls.ndjson",
            [
                '{"time":"' + stall_ts + '","delayMaxMs":' + huge_digits + "}",
                deep_json,
                json.dumps({"time": stall_ts, "delayMaxMs": 333, "rssMb": 400}),
            ],
        )
        res = self._run_check_traces()
        self.assertEqual(res.status, "WARN")
        joined = "\n".join(res.details)
        self.assertIn("1x server.trace.ndjson: Failure AfterHostile.fail (SurvivedHostileInputs)", joined)
        self.assertIn("Trace hygiene note (server.trace.ndjson): skipped 5 corrupt/malformed line(s)", joined)
        self.assertIn("event-loop-stalls.ndjson: 1 stall(s) since startup (max 333ms", joined)
        self.assertIn("Trace hygiene note (event-loop-stalls.ndjson): skipped 2 corrupt/malformed line(s)", joined)

    def test_opencode_get_api_provider_81s_interrupt_suppressed_only_after_recovery(self) -> None:
        oc_cause = (
            "InterruptError: All fibers interrupted without error\n"
            "    at GET /api/provider\n"
            "    at OpenCodeRuntime.loadOpenCode2DirectoryCatalog"
        )
        # 1. +81.6s GET /api/provider and GET /api/model interrupts suppressed when later trace recovers.
        self._write_trace(
            "server.trace.ndjson",
            [
                _make_span("GET /api/provider", tag="Interrupted", cause=oc_cause, trace_id="tid-oc-p", span_id="p1", end_ns=self._ns(81.6)),
                _make_span("GET /api/model", tag="Interrupted", cause=oc_cause, trace_id="tid-oc-p", span_id="p2", end_ns=self._ns(81.6)),
                _make_span("GET", tag="Success", trace_id="tid-oc-rec", span_id="r1", end_ns=self._ns(296.6), attributes={"url.path": "/api/experimental/usage/limits", "http.response.status_code": 200}),
            ],
        )
        res_rec = self._run_check_traces(max_probe_s=60.0)
        self.assertEqual(res_rec.status, "PASS", f"Expected PASS, got {res_rec}")

        # 2. Same +81.6s interrupts WITHOUT recovery -> MUST WARN (past cold_end_ns=75s).
        self._write_trace(
            "server.trace.ndjson",
            [
                _make_span("GET /api/provider", tag="Interrupted", cause=oc_cause, trace_id="tid-oc-nr", span_id="p1", end_ns=self._ns(81.6)),
                _make_span("GET /api/model", tag="Interrupted", cause=oc_cause, trace_id="tid-oc-nr", span_id="p2", end_ns=self._ns(81.6)),
            ],
        )
        res_unrec = self._run_check_traces(max_probe_s=60.0)
        self.assertEqual(res_unrec.status, "WARN")
        self.assertIn("2 non-success/warning span(s)", res_unrec.summary)

        # 3. Past opencode_cold_end_ns (+105s > 100s) even with recovery -> MUST WARN.
        self._write_trace(
            "server.trace.ndjson",
            [
                _make_span("GET /api/provider", tag="Interrupted", cause=oc_cause, trace_id="tid-oc-late", span_id="p1", end_ns=self._ns(105.0)),
                _make_span("GET", tag="Success", trace_id="tid-oc-rec", span_id="r1", end_ns=self._ns(296.6), attributes={"url.path": "/api/experimental/usage/limits", "http.response.status_code": 200}),
            ],
        )
        res_late = self._run_check_traces(max_probe_s=60.0)
        self.assertEqual(res_late.status, "WARN")
        self.assertIn("1 non-success/warning span(s)", res_late.summary)

        # 4. Within generic cold_end_ns (+30s <= 75s) WITHOUT recovery -> STILL suppressed.
        self._write_trace(
            "server.trace.ndjson",
            [
                _make_span("GET /api/provider", tag="Interrupted", cause=oc_cause, trace_id="tid-oc-early", span_id="p1", end_ns=self._ns(30.0)),
            ],
        )
        res_early = self._run_check_traces(max_probe_s=60.0)
        self.assertEqual(res_early.status, "PASS", f"Expected PASS, got {res_early}")

    def test_agy_401_get_mcp_server_states_suppressed_only_with_direct_success_parent(self) -> None:
        mcp_url = "http://127.0.0.1:44921/exa.language_server_pb.LanguageServerService/GetMcpServerStates"
        mcp_path = "/exa.language_server_pb.LanguageServerService/GetMcpServerStates"
        cause_401 = f"HttpClientError: StatusCode error (401 POST {mcp_url})"
        attrs_401 = {
            "http.request.method": "POST",
            "url.full": mcp_url,
            "url.path": mcp_path,
            "url.scheme": "http",
            "server.address": "127.0.0.1",
            "server.port": 44921,
            "http.response.status_code": 401,
            "error.type": "401",
        }

        # 1. Positive case across rotated files: inner 401 POST in .1, direct Success parent in active file.
        self._write_trace(
            "server.trace.ndjson.1",
            [
                _make_span(
                    "POST",
                    tag="Failure",
                    cause=cause_401,
                    trace_id="tid-agy-ok",
                    span_id="c1",
                    parent_span_id="p1",
                    end_ns=self._ns(300.001),
                    attributes=attrs_401,
                ),
            ],
            mtime_offset_s=300.5,
        )
        self._write_trace(
            "server.trace.ndjson",
            [
                _make_span(
                    "waitForAntigravityProfileMcpServers",
                    tag="Success",
                    trace_id="tid-agy-ok",
                    span_id="p1",
                    parent_span_id="outer",
                    end_ns=self._ns(300.002),
                ),
            ],
            mtime_offset_s=301.0,
        )
        res_ok = self._run_check_traces()
        self.assertEqual(res_ok.status, "PASS", f"Expected PASS, got {res_ok}")
        self.assertIn("1 note(s)", res_ok.summary)
        self.assertTrue(
            any(
                "Antigravity note: 1 agy 401 GetMcpServerStates poll span(s) handled cleanly by waitForAntigravityProfileMcpServers"
                in d
                for d in res_ok.details
            ),
            f"Missing Antigravity info note: {res_ok.details}",
        )
        (self.logs_dir / "server.trace.ndjson.1").unlink()

        # 2. Negative cases: EVERY one of these MUST still trigger WARN.
        self._write_trace(
            "server.trace.ndjson",
            [
                # (a) Non-401 status (500) under valid Success parent -> WARN
                _make_span("POST", tag="Failure", cause=f"HttpClientError: StatusCode error (500 POST {mcp_url})", trace_id="t-500", span_id="c1", parent_span_id="p1", end_ns=self._ns(310.0), attributes={**attrs_401, "http.response.status_code": 500}),
                _make_span("waitForAntigravityProfileMcpServers", tag="Success", trace_id="t-500", span_id="p1", end_ns=self._ns(310.01)),
                # (b) Non-loopback host -> WARN
                _make_span("POST", tag="Failure", cause="HttpClientError: StatusCode error (401 POST http://10.0.0.2:44921/exa.language_server_pb.LanguageServerService/GetMcpServerStates)", trace_id="t-nonloop", span_id="c1", parent_span_id="p1", end_ns=self._ns(311.0)),
                _make_span("waitForAntigravityProfileMcpServers", tag="Success", trace_id="t-nonloop", span_id="p1", end_ns=self._ns(311.01)),
                # (c) Different RPC path -> WARN
                _make_span("POST", tag="Failure", cause="HttpClientError: StatusCode error (401 POST http://127.0.0.1:44921/exa.language_server_pb.LanguageServerService/OtherRpc)", trace_id="t-otherpath", span_id="c1", parent_span_id="p1", end_ns=self._ns(312.0)),
                _make_span("waitForAntigravityProfileMcpServers", tag="Success", trace_id="t-otherpath", span_id="p1", end_ns=self._ns(312.01)),
                # (d) Unparented 401 -> WARN
                _make_span("POST", tag="Failure", cause=cause_401, trace_id="t-unparented", span_id="c1", parent_span_id=None, end_ns=self._ns(313.0), attributes=attrs_401),
                # (e) Failed parent waitForAntigravityProfileMcpServers -> BOTH child and parent WARN (2 spans)
                _make_span("POST", tag="Failure", cause=cause_401, trace_id="t-failparent", span_id="c1", parent_span_id="p1", end_ns=self._ns(314.0), attributes=attrs_401),
                _make_span("waitForAntigravityProfileMcpServers", tag="Failure", cause="BoomError: parent failed", trace_id="t-failparent", span_id="p1", end_ns=self._ns(314.01)),
                # (f) Grandchild (direct parent is OtherHelper, not waitForAntigravityProfileMcpServers) -> WARN
                _make_span("POST", tag="Failure", cause=cause_401, trace_id="t-grand", span_id="c1", parent_span_id="mid", end_ns=self._ns(315.0), attributes=attrs_401),
                _make_span("OtherHelper", tag="Success", trace_id="t-grand", span_id="mid", parent_span_id="gp", end_ns=self._ns(315.01)),
                _make_span("waitForAntigravityProfileMcpServers", tag="Success", trace_id="t-grand", span_id="gp", end_ns=self._ns(315.02)),
                # (g) Success parent in a DIFFERENT traceId -> WARN
                _make_span("POST", tag="Failure", cause=cause_401, trace_id="t-diff-child", span_id="c1", parent_span_id="shared-p", end_ns=self._ns(316.0), attributes=attrs_401),
                _make_span("waitForAntigravityProfileMcpServers", tag="Success", trace_id="t-diff-parent", span_id="shared-p", end_ns=self._ns(316.01)),
                # (h) Mismatched attributes (status_code=403) -> WARN
                _make_span("POST", tag="Failure", cause=cause_401, trace_id="t-badattr", span_id="c1", parent_span_id="p1", end_ns=self._ns(317.0), attributes={**attrs_401, "http.response.status_code": 403}),
                _make_span("waitForAntigravityProfileMcpServers", tag="Success", trace_id="t-badattr", span_id="p1", end_ns=self._ns(317.01)),
            ],
        )
        # (i) desktop.trace.ndjson must never suppress -> WARN
        self._write_trace(
            "desktop.trace.ndjson",
            [
                _make_span("POST", tag="Failure", cause=cause_401, trace_id="t-desk", span_id="c1", parent_span_id="p1", end_ns=self._ns(318.0), attributes=attrs_401),
                _make_span("waitForAntigravityProfileMcpServers", tag="Success", trace_id="t-desk", span_id="p1", end_ns=self._ns(318.01)),
            ],
        )
        res_neg = self._run_check_traces()
        self.assertEqual(res_neg.status, "WARN")
        # 8 server POSTs + 1 failed waitForAntigravityProfileMcpServers + 1 desktop POST = 10 spans
        self.assertIn("10 non-success/warning span(s)", res_neg.summary, f"Unexpected summary: {res_neg}")
        self.assertFalse(any("Antigravity note:" in d for d in res_neg.details))

    def test_agy_401_hardening_mandatory_attrs_anchored_cause_and_parent_time_bounds(self) -> None:
        mcp_url = "http://127.0.0.1:44921/exa.language_server_pb.LanguageServerService/GetMcpServerStates"
        mcp_path = "/exa.language_server_pb.LanguageServerService/GetMcpServerStates"
        cause_401 = f"HttpClientError: StatusCode error (401 POST {mcp_url})"
        valid_attrs = {
            "http.request.method": "POST",
            "url.full": mcp_url,
            "url.path": mcp_path,
            "url.scheme": "http",
            "server.address": "127.0.0.1",
            "server.port": 44921,
            "http.response.status_code": 401,
            "error.type": "401",
        }

        cases: list[tuple[str, str, dict[str, Any] | None, dict[str, Any] | None]] = [
            # Mandatory attribute validation (Item 9)
            ("empty-attrs", cause_401, {}, None),
            ("missing-method", cause_401, {k: v for k, v in valid_attrs.items() if k != "http.request.method"}, None),
            ("wrong-method", cause_401, {**valid_attrs, "http.request.method": "GET"}, None),
            ("missing-status", cause_401, {k: v for k, v in valid_attrs.items() if k != "http.response.status_code"}, None),
            ("bool-status", cause_401, {**valid_attrs, "http.response.status_code": True}, None),
            ("str-status", cause_401, {**valid_attrs, "http.response.status_code": "401"}, None),
            ("wrong-scheme", cause_401, {**valid_attrs, "url.scheme": "https"}, None),
            ("missing-server-port", cause_401, {k: v for k, v in valid_attrs.items() if k != "server.port"}, None),
            ("bool-server-port", cause_401, {**valid_attrs, "server.port": True}, None),
            ("wrong-server-port", cause_401, {**valid_attrs, "server.port": 44922}, None),
            ("wrong-url-full", cause_401, {**valid_attrs, "url.full": mcp_url + "?x=1"}, None),
            # Anchored cause regex (Item 10)
            ("query-spoof", f"HttpClientError: StatusCode error (401 POST {mcp_url}?x=1)", valid_attrs, None),
            ("prefix-spoof", f"Injected: {cause_401}", valid_attrs, None),
            ("suffix-spoof", f"{cause_401} trailing", valid_attrs, None),
            ("leading-zero-port", "HttpClientError: StatusCode error (401 POST http://127.0.0.1:044921/exa.language_server_pb.LanguageServerService/GetMcpServerStates)", valid_attrs, None),
        ]

        lines: list[str] = []
        for idx, (cid, cause, attrs, _) in enumerate(cases):
            tid = f"t-agy-hard-{cid}"
            t_base = 330.0 + idx
            lines.append(
                _make_span(
                    "POST",
                    tag="Failure",
                    cause=cause,
                    trace_id=tid,
                    span_id="c1",
                    parent_span_id="p1",
                    end_ns=self._ns(t_base + 0.002),
                    duration_ms=2.0,
                    attributes=attrs or {},
                )
            )
            lines.append(
                _make_span(
                    "waitForAntigravityProfileMcpServers",
                    tag="Success",
                    trace_id=tid,
                    span_id="p1",
                    end_ns=self._ns(t_base + 0.005),
                    duration_ms=10.0,
                )
            )

        # Parent time-bound validation (Item 11):
        # 1. Child ends >50ms AFTER parent end -> WARN
        lines.append(_make_span("POST", tag="Failure", cause=cause_401, trace_id="t-after-parent", span_id="c1", parent_span_id="p1", end_ns=self._ns(380.200), duration_ms=2.0, attributes=valid_attrs))
        lines.append(_make_span("waitForAntigravityProfileMcpServers", tag="Success", trace_id="t-after-parent", span_id="p1", end_ns=self._ns(380.010), duration_ms=10.0))
        # 2. Child ends >50ms BEFORE parent start -> WARN
        lines.append(_make_span("POST", tag="Failure", cause=cause_401, trace_id="t-before-parent", span_id="c1", parent_span_id="p1", end_ns=self._ns(381.000), duration_ms=2.0, attributes=valid_attrs))
        lines.append(_make_span("waitForAntigravityProfileMcpServers", tag="Success", trace_id="t-before-parent", span_id="p1", end_ns=self._ns(381.500), duration_ms=10.0))
        # 3. Parent missing startTimeUnixNano -> WARN
        lines.append(_make_span("POST", tag="Failure", cause=cause_401, trace_id="t-missing-pstart", span_id="c1", parent_span_id="p1", end_ns=self._ns(382.002), duration_ms=2.0, attributes=valid_attrs))
        lines.append(json.dumps({"type": "effect-span", "name": "waitForAntigravityProfileMcpServers", "traceId": "t-missing-pstart", "spanId": "p1", "endTimeUnixNano": str(self._ns(382.005)), "exit": {"_tag": "Success"}, "attributes": {}}))
        # 4. Parent inverted bounds (start > end) -> WARN
        lines.append(_make_span("POST", tag="Failure", cause=cause_401, trace_id="t-inv-parent", span_id="c1", parent_span_id="p1", end_ns=self._ns(383.002), duration_ms=2.0, attributes=valid_attrs))
        lines.append(json.dumps({"type": "effect-span", "name": "waitForAntigravityProfileMcpServers", "traceId": "t-inv-parent", "spanId": "p1", "startTimeUnixNano": str(self._ns(383.050)), "endTimeUnixNano": str(self._ns(383.005)), "exit": {"_tag": "Success"}, "attributes": {}}))

        self._write_trace("server.trace.ndjson", lines)
        res = self._run_check_traces()
        self.assertEqual(res.status, "WARN")
        expected_total = len(cases) + 4
        self.assertIn(f"{expected_total} non-success/warning span(s)", res.summary, f"Unexpected: {res}")
        self.assertFalse(any("Antigravity note:" in d for d in res.details))

    def test_outbox_executor_clean_user_stop_suppressed_only_with_cancel_unsettled_and_zero_errors(self) -> None:
        clean_cause = "InterruptError: All fibers interrupted without error\n    at sqlite"

        # 1. Positive case across rotated files (real user-stop timing: +0.002s child, +0.873s root, within 3s window).
        self._write_trace(
            "server.trace.ndjson.1",
            [
                _make_span("EffectOutbox.cancelUnsettled", tag="Success", trace_id="tid-stop-cmd", span_id="can1", parent_span_id="disp1", end_ns=self._ns(400.0)),
                _make_span("sqlite", tag="Interrupted", cause=clean_cause, trace_id="tid-exec-ok", span_id="e3", parent_span_id="e2", end_ns=self._ns(400.002)),
                _make_span("sql.transaction", tag="Interrupted", cause=clean_cause, trace_id="tid-exec-ok", span_id="e2", parent_span_id="e1", end_ns=self._ns(400.872)),
                _make_span("ProviderTurnStartService.start", tag="Interrupted", cause=clean_cause, trace_id="tid-exec-ok", span_id="e1", parent_span_id="e0", end_ns=self._ns(400.8725)),
            ],
            mtime_offset_s=400.9,
        )
        self._write_trace(
            "server.trace.ndjson",
            [
                _make_span("OrchestrationEffectExecutorV2.execute", tag="Interrupted", cause=clean_cause, trace_id="tid-exec-ok", span_id="e0", parent_span_id=None, end_ns=self._ns(400.873)),
            ],
            mtime_offset_s=401.0,
        )
        res_ok = self._run_check_traces()
        self.assertEqual(res_ok.status, "PASS", f"Expected PASS, got {res_ok}")
        self.assertEqual(res_ok.details, [])
        (self.logs_dir / "server.trace.ndjson.1").unlink()

        # 2. Negative case: NO EffectOutbox.cancelUnsettled Success -> MUST WARN.
        self._write_trace(
            "server.trace.ndjson",
            [
                _make_span("sqlite", tag="Interrupted", cause=clean_cause, trace_id="t-nocancel", span_id="c1", parent_span_id="r0", end_ns=self._ns(410.0)),
                _make_span("OrchestrationEffectExecutorV2.execute", tag="Interrupted", cause=clean_cause, trace_id="t-nocancel", span_id="r0", parent_span_id=None, end_ns=self._ns(410.1)),
            ],
        )
        res_nocancel = self._run_check_traces()
        self.assertEqual(res_nocancel.status, "WARN")
        self.assertIn("2 non-success/warning span(s)", res_nocancel.summary)

        # 3. Negative cases even WITH a Success EffectOutbox.cancelUnsettled at +500.0s:
        self._write_trace(
            "server.trace.ndjson",
            [
                # Failed cancelUnsettled at +450.0s must NOT authorize +451.0s interrupt (also reports itself)
                _make_span("EffectOutbox.cancelUnsettled", tag="Failure", cause="SqliteError: busy", trace_id="t-can-fail", span_id="cf", end_ns=self._ns(450.0)),
                _make_span("OrchestrationEffectExecutorV2.execute", tag="Interrupted", cause=clean_cause, trace_id="t-after-fail-can", span_id="rf", parent_span_id=None, end_ns=self._ns(451.0)),
                # Valid Success cancelUnsettled at +500.0s
                _make_span("EffectOutbox.cancelUnsettled", tag="Success", trace_id="t-can-ok", span_id="cok", end_ns=self._ns(500.0)),
                # (a) Interrupt BEFORE cancelUnsettled (+499.0s < +500.0s) -> WARN
                _make_span("OrchestrationEffectExecutorV2.execute", tag="Interrupted", cause=clean_cause, trace_id="t-before", span_id="rb", parent_span_id=None, end_ns=self._ns(499.0)),
                # (b) Interrupt >3s AFTER cancelUnsettled (+503.5s > +503.0s) -> WARN
                _make_span("OrchestrationEffectExecutorV2.execute", tag="Interrupted", cause=clean_cause, trace_id="t-late", span_id="rl", parent_span_id=None, end_ns=self._ns(503.5)),
                # (c) Failure in same traceId -> NEITHER root NOR child suppressed (3 spans WARN)
                _make_span("sqlite", tag="Failure", cause="SqliteError: malformed", trace_id="t-with-err", span_id="ef", parent_span_id="ec", end_ns=self._ns(501.0)),
                _make_span("ProjectionStore.visitHistory", tag="Interrupted", cause=clean_cause, trace_id="t-with-err", span_id="ec", parent_span_id="er", end_ns=self._ns(501.1)),
                _make_span("OrchestrationEffectExecutorV2.execute", tag="Interrupted", cause=clean_cause, trace_id="t-with-err", span_id="er", parent_span_id=None, end_ns=self._ns(501.2)),
                # (d) Non-root OrchestrationEffectExecutorV2.execute (has parentSpanId) -> WARN
                _make_span("OrchestrationEffectExecutorV2.execute", tag="Interrupted", cause=clean_cause, trace_id="t-nonroot", span_id="rn", parent_span_id="outer", end_ns=self._ns(501.5)),
                # (e) Custom interrupt cause under valid root (within 3s) -> child MUST WARN (root suppressed)
                _make_span("sqlite", tag="Interrupted", cause="CustomInterrupt: forced", trace_id="t-custom", span_id="cc", parent_span_id="cr", end_ns=self._ns(502.0)),
                _make_span("OrchestrationEffectExecutorV2.execute", tag="Interrupted", cause=clean_cause, trace_id="t-custom", span_id="cr", parent_span_id=None, end_ns=self._ns(502.1)),
                # (f) Orphan sqlite interrupt within 3s of cancelUnsettled (no outbox root) -> WARN
                _make_span("sqlite", tag="Interrupted", cause=clean_cause, trace_id="t-orphan", span_id="or1", parent_span_id=None, end_ns=self._ns(502.5)),
            ],
        )
        res_neg = self._run_check_traces()
        self.assertEqual(res_neg.status, "WARN")
        # 1 failed cancel + 1 after-fail-can + 1 before + 1 late + 3 with-err + 1 nonroot + 1 custom child + 1 orphan = 10
        self.assertIn("10 non-success/warning span(s)", res_neg.summary, f"Unexpected summary: {res_neg}")

    def test_outbox_and_ws_rpc_hardening_malformed_ts_taint_ids_exact_marker_and_parent_types(self) -> None:
        clean_cause = "InterruptError: All fibers interrupted without error"
        self.assertIsNone(t3v._safe_int_ns(None))
        self.assertIsNone(t3v._safe_int_ns(""))
        self.assertIsNone(t3v._safe_int_ns("   "))

        # Item 12: Failure/Die with missing/malformed/bool/huge endTimeUnixNano MUST still taint traceId!
        bad_ts_values: list[Any] = [None, "", "not-a-number", True, "9" * 5000]
        taint_lines: list[str] = [
            _make_span("EffectOutbox.cancelUnsettled", tag="Success", trace_id="t-can-ok", span_id="cok", end_ns=self._ns(600.0)),
        ]
        for idx, bad_ts in enumerate(bad_ts_values):
            tid = f"t-taint-{idx}"
            err_span: dict[str, Any] = {
                "type": "effect-span",
                "name": "sqlite",
                "traceId": tid,
                "spanId": "f1",
                "parentSpanId": "r0",
                "exit": {"_tag": "Die" if idx % 2 else "Failure", "cause": "CrashError: boom"},
            }
            if bad_ts is not None:
                err_span["endTimeUnixNano"] = bad_ts
            taint_lines.append(json.dumps(err_span))
            taint_lines.append(
                _make_span("OrchestrationEffectExecutorV2.execute", tag="Interrupted", cause=clean_cause, trace_id=tid, span_id="r0", parent_span_id=None, end_ns=self._ns(600.5))
            )
        # Also verify ws.rpc.* clean interrupt is NOT suppressed when sibling Failure has missing endTimeUnixNano
        taint_lines.append(json.dumps({"type": "effect-span", "name": "sqlite", "traceId": "t-ws-missing-ts", "spanId": "f1", "exit": {"_tag": "Failure", "cause": "Boom"}}))
        taint_lines.append(_make_span("ws.rpc.orchestration.subscribeThread", tag="Interrupted", cause=clean_cause, trace_id="t-ws-missing-ts", span_id="w0", parent_span_id=None, end_ns=self._ns(600.6), attributes={"rpc.transport": "websocket"}))

        self._write_trace("server.trace.ndjson", taint_lines)
        res_taint = self._run_check_traces()
        self.assertEqual(res_taint.status, "WARN")
        self.assertIn("6 non-success/warning span(s)", res_taint.summary, f"Unexpected: {res_taint}")
        self.assertTrue(any("skipped 6 corrupt/malformed line(s)" in d for d in res_taint.details))

        # Item 13: cancelUnsettled missing/empty/non-str traceId or spanId MUST NOT authorize suppression
        self._write_trace(
            "server.trace.ndjson",
            [
                _make_span("EffectOutbox.cancelUnsettled", tag="Success", trace_id="", span_id="s1", end_ns=self._ns(650.0)),
                _make_span("EffectOutbox.cancelUnsettled", tag="Success", trace_id="t1", span_id="  ", end_ns=self._ns(650.0)),
                json.dumps({"type": "effect-span", "name": "EffectOutbox.cancelUnsettled", "traceId": 123, "spanId": "s2", "endTimeUnixNano": str(self._ns(650.0)), "exit": {"_tag": "Success"}}),
                _make_span("OrchestrationEffectExecutorV2.execute", tag="Interrupted", cause=clean_cause, trace_id="t-unauth", span_id="r0", parent_span_id=None, end_ns=self._ns(650.5)),
            ],
        )
        res_unauth = self._run_check_traces()
        self.assertEqual(res_unauth.status, "WARN")
        self.assertIn("1 non-success/warning span(s)", res_unauth.summary)

        # Item 14 (exact marker equality) & Item 15 (strict parentSpanId root check: reject 0/False/[]/{})
        strict_lines: list[str] = [
            _make_span("EffectOutbox.cancelUnsettled", tag="Success", trace_id="t-can-strict", span_id="cs1", end_ns=self._ns(700.0)),
            # Prefix/suffix spoofing on interrupt first line -> MUST WARN
            _make_span("OrchestrationEffectExecutorV2.execute", tag="Interrupted", cause=f"Wrapped: {clean_cause}", trace_id="t-pre-spoof", span_id="r0", parent_span_id=None, end_ns=self._ns(700.5)),
            _make_span("OrchestrationEffectExecutorV2.execute", tag="Interrupted", cause=f"{clean_cause} (extra)", trace_id="t-suf-spoof", span_id="r0", parent_span_id=None, end_ns=self._ns(700.6)),
            _make_span("ws.rpc.project.list", tag="Interrupted", cause=f"Spoof {clean_cause}", trace_id="t-ws-spoof", span_id="w0", parent_span_id=None, end_ns=self._ns(700.7), attributes={"rpc.transport": "websocket"}),
        ]
        # Falsy non-string parentSpanId values (0, False, [], {}) MUST NOT pass root check
        for idx, bad_parent in enumerate((0, False, [], {})):
            strict_lines.append(
                json.dumps({
                    "type": "effect-span",
                    "name": "OrchestrationEffectExecutorV2.execute",
                    "traceId": f"t-bad-parent-{idx}",
                    "spanId": "r0",
                    "parentSpanId": bad_parent,
                    "endTimeUnixNano": str(self._ns(700.8)),
                    "exit": {"_tag": "Interrupted", "cause": clean_cause},
                })
            )
        strict_lines.append(
            json.dumps({
                "type": "effect-span",
                "name": "ws.rpc.project.list",
                "traceId": "t-ws-bad-parent",
                "spanId": "w0",
                "parentSpanId": 0,
                "endTimeUnixNano": str(self._ns(700.9)),
                "attributes": {"rpc.transport": "websocket"},
                "exit": {"_tag": "Interrupted", "cause": clean_cause},
            })
        )
        self._write_trace("server.trace.ndjson", strict_lines)
        res_strict = self._run_check_traces()
        self.assertEqual(res_strict.status, "WARN")
        # 3 spoofed markers + 4 outbox bad parents + 1 ws bad parent = 8
        self.assertIn("8 non-success/warning span(s)", res_strict.summary, f"Unexpected: {res_strict}")

    def test_benign_suppressed_agy_401_does_not_taint_clean_user_stop_in_same_trace(self) -> None:
        clean_cause = "InterruptError: All fibers interrupted without error"
        mcp_url = "http://127.0.0.1:44921/exa.language_server_pb.LanguageServerService/GetMcpServerStates"
        mcp_path = "/exa.language_server_pb.LanguageServerService/GetMcpServerStates"
        cause_401 = f"HttpClientError: StatusCode error (401 POST {mcp_url})"
        valid_attrs = {
            "http.request.method": "POST",
            "url.full": mcp_url,
            "url.path": mcp_path,
            "url.scheme": "http",
            "server.address": "127.0.0.1",
            "server.port": 44921,
            "http.response.status_code": 401,
            "error.type": "401",
        }

        # 1. Confirmed benign agy 401 + clean user-stop OrchestrationEffectExecutorV2.execute in SAME traceId -> PASS + info note!
        self._write_trace(
            "server.trace.ndjson",
            [
                _make_span("POST", tag="Failure", cause=cause_401, trace_id="tid-ag-stop", span_id="m1", parent_span_id="w1", end_ns=self._ns(800.002), duration_ms=2.0, attributes=valid_attrs),
                _make_span("waitForAntigravityProfileMcpServers", tag="Success", trace_id="tid-ag-stop", span_id="w1", parent_span_id="e0", end_ns=self._ns(800.005), duration_ms=10.0),
                _make_span("EffectOutbox.cancelUnsettled", tag="Success", trace_id="tid-cancel-cmd", span_id="can1", end_ns=self._ns(805.0)),
                _make_span("AcpAdapter.startTurn", tag="Interrupted", cause=clean_cause, trace_id="tid-ag-stop", span_id="e1", parent_span_id="e0", end_ns=self._ns(805.4)),
                _make_span("OrchestrationEffectExecutorV2.execute", tag="Interrupted", cause=clean_cause, trace_id="tid-ag-stop", span_id="e0", parent_span_id=None, end_ns=self._ns(805.5)),
            ],
        )
        res_ok = self._run_check_traces()
        self.assertEqual(res_ok.status, "PASS", f"Expected PASS, got {res_ok}")
        self.assertTrue(any("Antigravity note: 1 agy 401 GetMcpServerStates" in d for d in res_ok.details))

        # 2. Unverified 401 (no valid Success parent) in SAME traceId MUST STILL taint clean user stop -> BOTH WARN!
        self._write_trace(
            "server.trace.ndjson",
            [
                _make_span("POST", tag="Failure", cause=cause_401, trace_id="tid-ag-badparent", span_id="m1", parent_span_id="w1", end_ns=self._ns(810.002), duration_ms=2.0, attributes=valid_attrs),
                _make_span("waitForAntigravityProfileMcpServers", tag="Failure", cause="ParentErr", trace_id="tid-ag-badparent", span_id="w1", parent_span_id="e0", end_ns=self._ns(810.005), duration_ms=10.0),
                _make_span("EffectOutbox.cancelUnsettled", tag="Success", trace_id="tid-cancel-cmd2", span_id="can2", end_ns=self._ns(812.0)),
                _make_span("OrchestrationEffectExecutorV2.execute", tag="Interrupted", cause=clean_cause, trace_id="tid-ag-badparent", span_id="e0", parent_span_id=None, end_ns=self._ns(812.5)),
            ],
        )
        res_badp = self._run_check_traces()
        self.assertEqual(res_badp.status, "WARN")
        # 1 POST 401 + 1 failed parent + 1 Interrupted OrchestrationEffectExecutorV2.execute = 3
        self.assertIn("3 non-success/warning span(s)", res_badp.summary, f"Unexpected: {res_badp}")

        # 3. Benign 401 + ANOTHER malformed-timestamp Failure in SAME traceId MUST STILL taint clean user stop -> WARN!
        self._write_trace(
            "server.trace.ndjson",
            [
                _make_span("POST", tag="Failure", cause=cause_401, trace_id="tid-ag-otherfail", span_id="m1", parent_span_id="w1", end_ns=self._ns(820.002), duration_ms=2.0, attributes=valid_attrs),
                _make_span("waitForAntigravityProfileMcpServers", tag="Success", trace_id="tid-ag-otherfail", span_id="w1", parent_span_id="e0", end_ns=self._ns(820.005), duration_ms=10.0),
                json.dumps({"type": "effect-span", "name": "sqlite", "traceId": "tid-ag-otherfail", "spanId": "f1", "exit": {"_tag": "Failure", "cause": "DiskErr"}}),
                _make_span("EffectOutbox.cancelUnsettled", tag="Success", trace_id="tid-cancel-cmd3", span_id="can3", end_ns=self._ns(822.0)),
                _make_span("OrchestrationEffectExecutorV2.execute", tag="Interrupted", cause=clean_cause, trace_id="tid-ag-otherfail", span_id="e0", parent_span_id=None, end_ns=self._ns(822.5)),
            ],
        )
        res_other = self._run_check_traces()
        self.assertEqual(res_other.status, "WARN")
        self.assertIn("1 non-success/warning span(s)", res_other.summary, f"Unexpected: {res_other}")
        self.assertTrue(any("Interrupted OrchestrationEffectExecutorV2.execute" in d for d in res_other.details))

        # 4. Unparented / absent-parent 401 + clean user stop in SAME traceId MUST still taint & WARN!
        self._write_trace(
            "server.trace.ndjson",
            [
                _make_span("POST", tag="Failure", cause=cause_401, trace_id="tid-ag-unparented", span_id="m1", parent_span_id=None, end_ns=self._ns(830.002), duration_ms=2.0, attributes=valid_attrs),
                _make_span("EffectOutbox.cancelUnsettled", tag="Success", trace_id="tid-cancel-cmd4", span_id="can4", end_ns=self._ns(831.0)),
                _make_span("OrchestrationEffectExecutorV2.execute", tag="Interrupted", cause=clean_cause, trace_id="tid-ag-unparented", span_id="e0", parent_span_id=None, end_ns=self._ns(831.5)),
                # Also absent parent spanId (points to nonexistent parent)
                _make_span("POST", tag="Failure", cause=cause_401, trace_id="tid-ag-absentparent", span_id="m2", parent_span_id="missing-w", end_ns=self._ns(832.002), duration_ms=2.0, attributes=valid_attrs),
                _make_span("EffectOutbox.cancelUnsettled", tag="Success", trace_id="tid-cancel-cmd5", span_id="can5", end_ns=self._ns(833.0)),
                _make_span("OrchestrationEffectExecutorV2.execute", tag="Interrupted", cause=clean_cause, trace_id="tid-ag-absentparent", span_id="e0", parent_span_id=None, end_ns=self._ns(833.5)),
            ],
        )
        res_unp = self._run_check_traces()
        self.assertEqual(res_unp.status, "WARN")
        # 2 POST 401 + 2 Interrupted OrchestrationEffectExecutorV2.execute = 4
        self.assertIn("4 non-success/warning span(s)", res_unp.summary, f"Unexpected: {res_unp}")

        # 5. Out-of-bounds Success waitForAntigravityProfileMcpServers parent + 401 + clean user stop in SAME traceId MUST still taint & WARN!
        self._write_trace(
            "server.trace.ndjson",
            [
                _make_span("POST", tag="Failure", cause=cause_401, trace_id="tid-ag-oob", span_id="m1", parent_span_id="w1", end_ns=self._ns(840.200), duration_ms=2.0, attributes=valid_attrs),
                _make_span("waitForAntigravityProfileMcpServers", tag="Success", trace_id="tid-ag-oob", span_id="w1", parent_span_id="e0", end_ns=self._ns(840.010), duration_ms=10.0),
                _make_span("EffectOutbox.cancelUnsettled", tag="Success", trace_id="tid-cancel-cmd6", span_id="can6", end_ns=self._ns(841.0)),
                _make_span("OrchestrationEffectExecutorV2.execute", tag="Interrupted", cause=clean_cause, trace_id="tid-ag-oob", span_id="e0", parent_span_id=None, end_ns=self._ns(841.5)),
            ],
        )
        res_oob = self._run_check_traces()
        self.assertEqual(res_oob.status, "WARN")
        # 1 POST 401 + 1 Interrupted OrchestrationEffectExecutorV2.execute = 2
        self.assertIn("2 non-success/warning span(s)", res_oob.summary, f"Unexpected: {res_oob}")

    def test_cold_start_github_active_account_timeout_recovered_vs_unrecovered_and_post_cold_start(
        self,
    ) -> None:
        active_to = "VcsProcessTimeoutError: VCS process timed out in GitHubCredentials.activeAccount: gh (/home/frontstreet) after 3000ms"
        gh_msg = "GitHubCliTimeoutError: The GitHub CLI did not hand over a credential for github.com within 10 seconds."

        # 1. Positive (live boot shape): activeAccount 3000ms timeout (3 VcsProcess.* spans)
        #    under GitHubCredentials.lookup + GitHubCredentials.get timeout + caller cascade,
        #    all recovered by a clean subsequent GitHubCredentials.get Success -> PASS.
        self._write_trace(
            "server.trace.ndjson",
            [
                _make_span("VcsProcess.spawn", tag="Failure", cause=active_to, trace_id="tid-gh-boot", span_id="aa-1", parent_span_id="aa-2", end_ns=self._ns(20.422), duration_ms=3001.6),
                _make_span("VcsProcess.runUnbounded", tag="Failure", cause=active_to, trace_id="tid-gh-boot", span_id="aa-2", parent_span_id="aa-3", end_ns=self._ns(20.422), duration_ms=3001.8),
                _make_span("VcsProcess.run", tag="Failure", cause=active_to, trace_id="tid-gh-boot", span_id="aa-3", parent_span_id="lk-1", end_ns=self._ns(20.423), duration_ms=3001.9),
                _make_span("GitHubCredentials.lookup", tag="Failure", cause=gh_msg, trace_id="tid-gh-boot", span_id="lk-1", parent_span_id="g-1", end_ns=self._ns(33.213)),
                _make_span("GitHubCredentials.get", tag="Failure", cause=gh_msg, trace_id="tid-gh-boot", span_id="g-1", parent_span_id="r-1", end_ns=self._ns(33.213)),
                _make_span("GitHubRest.credential", tag="Failure", cause="GitHubFailure: ", trace_id="tid-gh-boot", span_id="r-1", parent_span_id=None, end_ns=self._ns(33.214)),
                _make_span("GitHubCredentials.get", tag="Success", trace_id="tid-gh-ok", span_id="ok-1", end_ns=self._ns(94.157)),
            ],
        )
        res_live = self._run_check_traces()
        self.assertEqual(res_live.status, "PASS", f"Expected PASS, got {res_live}")
        self.assertTrue(
            any("6 GitHubCredentials.get timeout span(s) subsequently recovered" in d for d in res_live.details),
            f"Unexpected details: {res_live.details}",
        )

        # 2. Positive (standalone cold-start activeAccount without .get stack trace) + later clean recovery -> PASS.
        self._write_trace(
            "server.trace.ndjson",
            [
                _make_span("VcsProcess.spawn", tag="Failure", cause=active_to, trace_id="tid-aa-only", span_id="aa-1", parent_span_id="aa-2", end_ns=self._ns(20.4)),
                _make_span("VcsProcess.runUnbounded", tag="Failure", cause=active_to, trace_id="tid-aa-only", span_id="aa-2", parent_span_id="aa-3", end_ns=self._ns(20.4)),
                _make_span("VcsProcess.run", tag="Failure", cause=active_to, trace_id="tid-aa-only", span_id="aa-3", parent_span_id="lk-ok", end_ns=self._ns(20.4)),
                _make_span("GitHubCredentials.get", tag="Success", trace_id="tid-aa-rec", span_id="ok-1", end_ns=self._ns(90.0)),
            ],
        )
        res_standalone = self._run_check_traces()
        self.assertEqual(res_standalone.status, "PASS", f"Expected PASS, got {res_standalone}")
        self.assertTrue(
            any("3 GitHubCredentials.get timeout span(s) subsequently recovered" in d for d in res_standalone.details)
        )

        # 3. Negative (UNRECOVERED cold-start activeAccount, including same-trace Success which MUST be
        #    excluded by _is_github_creds_failure) -> ALL 3 spans MUST WARN.
        self._write_trace(
            "server.trace.ndjson",
            [
                _make_span("VcsProcess.spawn", tag="Failure", cause=active_to, trace_id="tid-aa-norec", span_id="aa-1", parent_span_id="aa-2", end_ns=self._ns(20.4)),
                _make_span("VcsProcess.runUnbounded", tag="Failure", cause=active_to, trace_id="tid-aa-norec", span_id="aa-2", parent_span_id="aa-3", end_ns=self._ns(20.4)),
                _make_span("VcsProcess.run", tag="Failure", cause=active_to, trace_id="tid-aa-norec", span_id="aa-3", parent_span_id="lk-1", end_ns=self._ns(20.4)),
                # Same traceId as activeAccount failure -> must NOT count as clean subsequent recovery.
                _make_span("GitHubCredentials.get", tag="Success", trace_id="tid-aa-norec", span_id="same-ok", end_ns=self._ns(25.0)),
                # Pre-timeout Success in another trace -> must NOT count as subsequent recovery.
                _make_span("GitHubCredentials.get", tag="Success", trace_id="tid-earlier-ok", span_id="early-ok", end_ns=self._ns(10.0)),
            ],
        )
        res_unrec = self._run_check_traces()
        self.assertEqual(res_unrec.status, "WARN")
        self.assertIn("3 non-success/warning span(s)", res_unrec.summary, f"Unexpected: {res_unrec}")
        self.assertFalse(any("subsequently recovered" in d for d in res_unrec.details))

        # 4. Negative (POST-cold-start activeAccount timeout even WITH later clean recovery) -> ALL 3 MUST WARN.
        self._write_trace(
            "server.trace.ndjson",
            [
                _make_span("VcsProcess.spawn", tag="Failure", cause=active_to, trace_id="tid-aa-late", span_id="aa-1", parent_span_id="aa-2", end_ns=self._ns(120.0)),
                _make_span("VcsProcess.runUnbounded", tag="Failure", cause=active_to, trace_id="tid-aa-late", span_id="aa-2", parent_span_id="aa-3", end_ns=self._ns(120.0)),
                _make_span("VcsProcess.run", tag="Failure", cause=active_to, trace_id="tid-aa-late", span_id="aa-3", parent_span_id="lk-1", end_ns=self._ns(120.0)),
                _make_span("GitHubCredentials.get", tag="Success", trace_id="tid-aa-late-rec", span_id="ok-2", end_ns=self._ns(200.0)),
            ],
        )
        res_late = self._run_check_traces(max_probe_s=60.0)
        self.assertEqual(res_late.status, "WARN")
        self.assertIn("3 non-success/warning span(s)", res_late.summary, f"Unexpected: {res_late}")

        # 5. Negative (adversarial): (a) non-timeout activeAccount failure during cold-start, AND
        #    (b) cold-start activeAccount timeout whose parent GitHubCredentials.lookup failed with a
        #    NON-timeout error (GitHubNotSignedInError) -> non-timeout lookup/caller MUST NOT be
        #    suppressed via cold_gh_creds_ancestors!
        self._write_trace(
            "server.trace.ndjson",
            [
                _make_span("VcsProcess.spawn", tag="Failure", cause="VcsProcessExitError: gh exited 1 in GitHubCredentials.activeAccount", trace_id="tid-aa-exit", span_id="ex-1", end_ns=self._ns(18.0)),
                _make_span("VcsProcess.run", tag="Failure", cause=active_to, trace_id="tid-aa-non-to-parent", span_id="aa-r", parent_span_id="lk-err", end_ns=self._ns(20.4)),
                _make_span("GitHubCredentials.lookup", tag="Failure", cause="GitHubNotSignedInError: not signed in", trace_id="tid-aa-non-to-parent", span_id="lk-err", parent_span_id="get-err", end_ns=self._ns(21.0)),
                _make_span("GitHubCredentials.get", tag="Failure", cause="GitHubNotSignedInError: not signed in", trace_id="tid-aa-non-to-parent", span_id="get-err", parent_span_id=None, end_ns=self._ns(21.1)),
                _make_span("GitHubCredentials.get", tag="Success", trace_id="tid-aa-rec2", span_id="ok-3", end_ns=self._ns(90.0)),
            ],
        )
        res_adv = self._run_check_traces()
        self.assertEqual(res_adv.status, "WARN")
        # 1 VcsProcessExitError + 1 GitHubCredentials.lookup + 1 GitHubCredentials.get = 3 warnings
        # (only the recovered cold-start activeAccount timeout VcsProcess.run is suppressed)
        self.assertIn("3 non-success/warning span(s)", res_adv.summary, f"Unexpected: {res_adv}")
        joined_adv = "\n".join(res_adv.details)
        self.assertIn("Failure GitHubCredentials.lookup", joined_adv)
        self.assertIn("Failure GitHubCredentials.get", joined_adv)
        self.assertIn("VcsProcessExitError", joined_adv)
        self.assertIn("1 GitHubCredentials.get timeout span(s) subsequently recovered", joined_adv)

        # 6. Standalone GitHubCredentials.activeAccount Failure spans:
        #    (a) Recovered cold-start (both VcsProcessTimeoutError and GitHubCliTimeoutError) -> PASS.
        self._write_trace(
            "server.trace.ndjson",
            [
                _make_span("GitHubCredentials.activeAccount", tag="Failure", cause=active_to, trace_id="tid-aa-span-1", span_id="aas-1", end_ns=self._ns(19.0)),
                _make_span("GitHubCredentials.activeAccount", tag="Failure", cause=gh_msg, trace_id="tid-aa-span-2", span_id="aas-2", end_ns=self._ns(20.0)),
                _make_span("GitHubCredentials.get", tag="Success", trace_id="tid-aa-span-ok", span_id="ok-4", end_ns=self._ns(90.0)),
            ],
        )
        res_aa_span_ok = self._run_check_traces()
        self.assertEqual(res_aa_span_ok.status, "PASS", f"Expected PASS, got {res_aa_span_ok}")
        self.assertTrue(
            any("2 GitHubCredentials.get timeout span(s) subsequently recovered" in d for d in res_aa_span_ok.details),
            f"Unexpected details: {res_aa_span_ok.details}",
        )

        #    (b) Standalone GitHubCredentials.activeAccount unrecovered + same-trace Success -> WARN.
        self._write_trace(
            "server.trace.ndjson",
            [
                _make_span("GitHubCredentials.activeAccount", tag="Failure", cause=active_to, trace_id="tid-aa-span-norec", span_id="aas-nr", end_ns=self._ns(19.0)),
                _make_span("GitHubCredentials.get", tag="Success", trace_id="tid-aa-span-norec", span_id="same-ok-2", end_ns=self._ns(25.0)),
            ],
        )
        res_aa_span_norec = self._run_check_traces()
        self.assertEqual(res_aa_span_norec.status, "WARN")
        self.assertIn("1 non-success/warning span(s)", res_aa_span_norec.summary, f"Unexpected: {res_aa_span_norec}")
        self.assertFalse(any("subsequently recovered" in d for d in res_aa_span_norec.details))

        #    (c) Standalone GitHubCredentials.activeAccount post-cold-start + non-timeout + unrelated repo path -> ALL WARN.
        self._write_trace(
            "server.trace.ndjson",
            [
                # Post-cold-start standalone activeAccount timeout (with later recovery) -> WARN
                _make_span("GitHubCredentials.activeAccount", tag="Failure", cause=active_to, trace_id="tid-aa-span-late", span_id="aas-late", end_ns=self._ns(120.0)),
                # Cold-start standalone activeAccount non-timeout error (even if nested cause mentions VcsProcessTimeoutError) -> WARN
                _make_span("GitHubCredentials.activeAccount", tag="Failure", cause="GitHubNotSignedInError: not signed in\n  [cause]: VcsProcessTimeoutError: inner", trace_id="tid-aa-span-nsi", span_id="aas-nsi", end_ns=self._ns(19.5)),
                # Unrelated repo path containing GitHubCredentials.activeAccount / GitHubCredentials.get -> 3 WARNs
                _make_span("VcsProcess.run", tag="Failure", cause="VcsProcessTimeoutError: VCS process timed out in GitVcsDriver.status: git -C /repo/GitHubCredentials.activeAccount status after 3000ms", trace_id="tid-path-aa", span_id="pa-1", end_ns=self._ns(20.0)),
                _make_span("VcsProcess.spawn", tag="Failure", cause="VcsProcessTimeoutError: VCS process timed out in GitVcsDriver.status: git -C /repo/GitHubCredentials.get status after 10000ms", trace_id="tid-path-get", span_id="pg-1", end_ns=self._ns(20.1)),
                _make_span("GitHubCredentials.activeAccount", tag="Failure", cause="VcsProcessTimeoutError: VCS process timed out in GitVcsDriver.status: git -C /repo/GitHubCredentials.activeAccount status after 3000ms", trace_id="tid-path-aa-span", span_id="pas-1", end_ns=self._ns(20.2)),
                _make_span("GitHubCredentials.get", tag="Success", trace_id="tid-aa-span-rec2", span_id="ok-5", end_ns=self._ns(200.0)),
            ],
        )
        res_aa_span_neg = self._run_check_traces(max_probe_s=60.0)
        self.assertEqual(res_aa_span_neg.status, "WARN")
        self.assertIn("5 non-success/warning span(s)", res_aa_span_neg.summary, f"Unexpected: {res_aa_span_neg}")
        self.assertFalse(any("subsequently recovered" in d for d in res_aa_span_neg.details))

    def test_cold_start_github_get_timeout_never_suppresses_non_timeout_ancestors(self) -> None:
        get_to = "VcsProcessTimeoutError: VCS process timed out in GitHubCredentials.get: gh (/home/frontstreet) after 10000ms"
        gh_msg = "GitHubCliTimeoutError: The GitHub CLI did not hand over a credential for github.com within 10 seconds."

        # 1. VcsProcess.run GitHubCredentials.get timeout seeds cold_gh_creds_ancestors,
        #    but its parent GitHubCredentials.lookup failed with GitHubNotSignedInError (non-timeout)
        #    -> MUST NOT suppress lookup, grandparent GitHubCredentials.get, or bare GitHubFailure above it!
        # 2. GitHubCredentials.get timeout whose parent GitHubRest.credential failed with GitHubNotSignedInError
        #    or GitHubFailure wrapping GitHubNotSignedInError or GitHubFailure: 403 Forbidden -> ALL MUST WARN!
        self._write_trace(
            "server.trace.ndjson",
            [
                # Chain A: VcsProcess.run (.get timeout) -> lookup (NotSignedIn) -> get (NotSignedIn) -> rest (bare GitHubFailure)
                _make_span("VcsProcess.run", tag="Failure", cause=get_to, trace_id="tid-anc-nsi", span_id="v-get", parent_span_id="lk-nsi", end_ns=self._ns(20.0)),
                _make_span("GitHubCredentials.lookup", tag="Failure", cause="GitHubNotSignedInError: not signed in", trace_id="tid-anc-nsi", span_id="lk-nsi", parent_span_id="get-nsi", end_ns=self._ns(20.1)),
                _make_span("GitHubCredentials.get", tag="Failure", cause="GitHubNotSignedInError: not signed in", trace_id="tid-anc-nsi", span_id="get-nsi", parent_span_id="rest-bare", end_ns=self._ns(20.2)),
                _make_span("GitHubRest.credential", tag="Failure", cause="GitHubFailure: ", trace_id="tid-anc-nsi", span_id="rest-bare", parent_span_id=None, end_ns=self._ns(20.3)),
                # Chain B: GitHubCredentials.get (timeout) -> GitHubRest.credential (NotSignedIn) -> listByHead (GitHubFailure wrapping NotSignedIn)
                _make_span("GitHubCredentials.get", tag="Failure", cause=gh_msg, trace_id="tid-anc-wrap", span_id="g-to", parent_span_id="r-nsi", end_ns=self._ns(21.0)),
                _make_span("GitHubRest.credential", tag="Failure", cause="GitHubNotSignedInError: not signed in", trace_id="tid-anc-wrap", span_id="r-nsi", parent_span_id="lbh-wrap", end_ns=self._ns(21.1)),
                _make_span("GitHubSourceControlProvider.listByHead", tag="Failure", cause="GitHubFailure: \n  [cause]: GitHubNotSignedInError: not signed in", trace_id="tid-anc-wrap", span_id="lbh-wrap", parent_span_id=None, end_ns=self._ns(21.2)),
                # Chain C: GitHubCredentials.get (timeout) -> listByHead (non-bare GitHubFailure: 403 Forbidden)
                _make_span("GitHubCredentials.get", tag="Failure", cause=gh_msg, trace_id="tid-anc-403", span_id="g-to2", parent_span_id="lbh-403", end_ns=self._ns(22.0)),
                _make_span("GitHubSourceControlProvider.listByHead", tag="Failure", cause="GitHubFailure: 403 Forbidden", trace_id="tid-anc-403", span_id="lbh-403", parent_span_id=None, end_ns=self._ns(22.1)),
                # Chain D (control): GitHubCredentials.get (timeout) -> listByHead (GitHubFailure wrapping GitHubCliTimeoutError) -> SUPPRESSED
                _make_span("GitHubCredentials.get", tag="Failure", cause=gh_msg, trace_id="tid-anc-ok", span_id="g-ok", parent_span_id="lbh-ok", end_ns=self._ns(23.0)),
                _make_span("GitHubSourceControlProvider.listByHead", tag="Failure", cause=f"GitHubFailure: \n  [cause]: {gh_msg}", trace_id="tid-anc-ok", span_id="lbh-ok", parent_span_id=None, end_ns=self._ns(23.1)),
                # Clean later recovery
                _make_span("GitHubCredentials.get", tag="Success", trace_id="tid-anc-rec", span_id="rec-1", end_ns=self._ns(90.0)),
            ],
        )
        res = self._run_check_traces()
        self.assertEqual(res.status, "WARN")
        # Suppressed: v-get, g-to, g-to2, g-ok, lbh-ok = 5 recovered timeout/cascade spans
        # Warnings: lk-nsi, get-nsi, rest-bare, r-nsi, lbh-wrap, lbh-403 = 6 non-timeout ancestor spans
        self.assertIn("6 non-success/warning span(s)", res.summary, f"Unexpected: {res}")
        joined = "\n".join(res.details)
        self.assertIn("Failure GitHubCredentials.lookup", joined)
        self.assertIn("Failure GitHubCredentials.get", joined)
        self.assertIn("Failure GitHubRest.credential", joined)
        self.assertIn("Failure GitHubSourceControlProvider.listByHead", joined)
        self.assertIn("5 GitHubCredentials.get timeout span(s) subsequently recovered", joined)

    def test_github_cascade_allowlist_anchors_nested_cause_and_trace_isolation(self) -> None:
        gh_msg = "GitHubCliTimeoutError: The GitHub CLI did not hand over a credential for github.com within 10 seconds."
        active_to = "VcsProcessTimeoutError: VCS process timed out in GitHubCredentials.activeAccount: gh (/home/frontstreet) after 3000ms"
        pr_op_ok = "PullRequestOperationError: Pull request operation summary failed: The GitHub CLI did not hand over a credential for github.com within 10 seconds."
        pr_prov_ok = "PullRequestProviderError: Pull request provider github failed in summary: The GitHub CLI did not hand over a credential for github.com within 10 seconds."
        sc_prov_ok = "SourceControlProviderError: Source control provider github failed in listChangeRequests: The GitHub CLI did not hand over a credential for github.com within 10 seconds."

        # 1. Positive controls:
        #    - bare "GitHubCliTimeoutError" (matches end anchor $)
        #    - all 3 allowlisted wrapper classes with exact phrase "The GitHub CLI did not hand over a credential for "
        #    - GitHubFailure: whose FIRST [cause] is GitHubCliTimeoutError (even if 2nd nested [cause] is non-timeout)
        #    - bare GitHubFailure: ancestor with ONLY indented JS `at ...` stack frames (no plain text lines)
        self._write_trace(
            "server.trace.ndjson",
            [
                _make_span("GitHubCredentials.get", tag="Failure", cause="GitHubCliTimeoutError", trace_id="tid-pos", span_id="g0", parent_span_id="p-bare-frames", end_ns=self._ns(20.0)),
                _make_span("GitHubRest.credential", tag="Failure", cause="GitHubFailure: \n    at failure (file:///driver.mjs:17:1)\n    at Array.map (<anonymous>)", trace_id="tid-pos", span_id="p-bare-frames", parent_span_id="p-first-cause", end_ns=self._ns(20.1)),
                _make_span(
                    "GitHubSourceControlProvider.listByHead",
                    tag="Failure",
                    cause=f"GitHubFailure: \n    at fromGitHubApiError (file:///driver.mjs:1:1) {{\n  [cause]: {gh_msg}\n    [cause]: VcsProcessExitError: exit 1\n}}",
                    trace_id="tid-pos",
                    span_id="p-first-cause",
                    parent_span_id=None,
                    end_ns=self._ns(20.2),
                ),
                _make_span("PullRequestReadCache.get", tag="Failure", cause=pr_op_ok, trace_id="tid-pos", span_id="s-op", parent_span_id="root", end_ns=self._ns(20.3)),
                _make_span("GitHubPullRequestProvider.summary", tag="Failure", cause=pr_prov_ok, trace_id="tid-pos", span_id="s-prov", parent_span_id="root", end_ns=self._ns(20.4)),
                _make_span("branchPullRequest", tag="Failure", cause=sc_prov_ok, trace_id="tid-pos", span_id="s-sc", parent_span_id="root", end_ns=self._ns(20.5)),
                _make_span("GitHubCredentials.get", tag="Success", trace_id="tid-pos-rec", span_id="rec-1", end_ns=self._ns(90.0)),
            ],
        )
        res_pos = self._run_check_traces()
        self.assertEqual(res_pos.status, "PASS", f"Expected PASS for positive controls, got {res_pos}")
        self.assertTrue(
            any("6 GitHubCredentials.get timeout span(s) subsequently recovered" in d for d in res_pos.details),
            f"Unexpected details: {res_pos.details}",
        )

        # 2. Start/end anchors on ^GitHubCliTimeoutError(?::|$):
        #    Both prefix before GitHubCliTimeoutError AND suffix GitHubCliTimeoutErrorExtra: MUST WARN
        #    both on GitHubCredentials.get directly AND on downstream parent/sibling spans!
        self._write_trace(
            "server.trace.ndjson",
            [
                # Direct GitHubCredentials.get with prefix & suffix spoofing -> 2 WARNs
                _make_span("GitHubCredentials.get", tag="Failure", cause=f"Prefix {gh_msg}", trace_id="tid-anch-pre", span_id="ap-1", end_ns=self._ns(20.0)),
                _make_span("GitHubCredentials.get", tag="Failure", cause="GitHubCliTimeoutErrorExtra: The GitHub CLI did not hand over a credential for github.com within 10 seconds.", trace_id="tid-anch-suf", span_id="as-1", end_ns=self._ns(20.1)),
                # Valid seed timeout in tid-anch-cascade (suppressed), with prefix/suffix parent & sibling -> 2 WARNs
                _make_span("GitHubCredentials.get", tag="Failure", cause=gh_msg, trace_id="tid-anch-cascade", span_id="ac-0", parent_span_id="ac-p", end_ns=self._ns(20.2)),
                _make_span("GitHubRest.credential", tag="Failure", cause=f"Prefix {gh_msg}", trace_id="tid-anch-cascade", span_id="ac-p", parent_span_id=None, end_ns=self._ns(20.3)),
                _make_span("GitHubRest.credential", tag="Failure", cause="GitHubCliTimeoutErrorExtra: The GitHub CLI did not hand over a credential for github.com within 10 seconds.", trace_id="tid-anch-cascade", span_id="ac-s", parent_span_id="other", end_ns=self._ns(20.4)),
                _make_span("GitHubCredentials.get", tag="Success", trace_id="tid-anch-rec", span_id="rec-1", end_ns=self._ns(90.0)),
            ],
        )
        res_anch = self._run_check_traces()
        self.assertEqual(res_anch.status, "WARN")
        self.assertIn("4 non-success/warning span(s)", res_anch.summary, f"Unexpected: {res_anch}")
        self.assertTrue(any("1 GitHubCredentials.get timeout span(s) subsequently recovered" in d for d in res_anch.details))

        # 3. Allowlist rejection & exact-phrase requirement (as BOTH parent AND sibling of a recovered timeout):
        disallowed_causes = [
            ("forbidden-prior", "GitHubApiForbiddenError: 403 (prior: GitHubCliTimeoutError)"),
            ("git-branch-name", "GitCommandError: rejected fix/GitHubCliTimeoutError"),
            ("forbidden-with-phrase", "GitHubApiForbiddenError: The GitHub CLI did not hand over a credential for github.com within 10 seconds."),
            ("allowlist-missing-phrase-prior", "PullRequestOperationError: 403 (prior: GitHubCliTimeoutError)"),
            ("allowlist-truncated-phrase", "PullRequestProviderError: Pull request provider failed: The GitHub CLI did not hand over a credential"),
            ("allowlist-unrelated-msg", "SourceControlProviderError: Source control provider github failed: 403 Forbidden"),
        ]
        allow_lines: list[str] = [
            _make_span("GitHubCredentials.get", tag="Success", trace_id="tid-allow-rec", span_id="rec-1", end_ns=self._ns(90.0)),
        ]
        for idx, (cid, bad_cause) in enumerate(disallowed_causes):
            tid = f"tid-allow-{cid}"
            t0 = 20.0 + idx * 0.5
            # Genuine cold-start timeout child (suppressed) -> bad parent (WARN) + bad sibling (WARN)
            allow_lines.append(_make_span("GitHubCredentials.get", tag="Failure", cause=gh_msg, trace_id=tid, span_id="g0", parent_span_id="p0", end_ns=self._ns(t0)))
            allow_lines.append(_make_span("PullRequestReadCache.get", tag="Failure", cause=bad_cause, trace_id=tid, span_id="p0", parent_span_id=None, end_ns=self._ns(t0 + 0.1)))
            allow_lines.append(_make_span("PullRequestSyncReactor.syncGroup", tag="Failure", cause=bad_cause, trace_id=tid, span_id="s0", parent_span_id="other", end_ns=self._ns(t0 + 0.2)))
        self._write_trace("server.trace.ndjson", allow_lines)
        res_allow = self._run_check_traces()
        self.assertEqual(res_allow.status, "WARN")
        self.assertIn(f"{len(disallowed_causes) * 2} non-success/warning span(s)", res_allow.summary, f"Unexpected: {res_allow}")
        self.assertTrue(
            any(f"{len(disallowed_causes)} GitHubCredentials.get timeout span(s) subsequently recovered" in d for d in res_allow.details),
            f"Unexpected details: {res_allow.details}",
        )

        # 4. Credential/VCS span-name guard (t3-verify:1332-1340):
        #    All 6 credential/VCS span names carrying cascade-compatible wrapper or bare GitHubFailure
        #    or mismatched timeout messages in a recovered trace MUST WARN!
        guarded_cases = [
            ("GitHubCredentials.get", pr_op_ok),
            ("GitHubCredentials.lookup", active_to),
            ("GitHubCredentials.activeAccount", pr_op_ok),
            ("VcsProcess.spawn", gh_msg),
            ("VcsProcess.runUnbounded", pr_op_ok),
            ("VcsProcess.run", "GitHubFailure: "),
        ]
        guard_lines: list[str] = [
            _make_span("GitHubCredentials.get", tag="Success", trace_id="tid-guard-rec", span_id="rec-1", end_ns=self._ns(90.0)),
        ]
        for idx, (sname, bad_cause) in enumerate(guarded_cases):
            tid = f"tid-guard-{idx}"
            t0 = 20.0 + idx * 0.5
            guard_lines.append(_make_span("GitHubCredentials.get", tag="Failure", cause=gh_msg, trace_id=tid, span_id="g0", parent_span_id="p0", end_ns=self._ns(t0)))
            guard_lines.append(_make_span(sname, tag="Failure", cause=bad_cause, trace_id=tid, span_id="p0", parent_span_id=None, end_ns=self._ns(t0 + 0.1)))
        self._write_trace("server.trace.ndjson", guard_lines)
        res_guard = self._run_check_traces()
        self.assertEqual(res_guard.status, "WARN")
        self.assertIn(f"{len(guarded_cases)} non-success/warning span(s)", res_guard.summary, f"Unexpected: {res_guard}")
        self.assertTrue(any(f"{len(guarded_cases)} GitHubCredentials.get timeout span(s) subsequently recovered" in d for d in res_guard.details))

        # 5. Only FIRST nested [cause] counts (t3-verify:1351) AND bare GitHubFailure: with plain text lines rejected (t3-verify:1352):
        second_cause_only = (
            "GitHubFailure: \n"
            "    at fromGitHubApiError (file:///driver.mjs:1:1) {\n"
            "  [cause]: GitHubApiForbiddenError: 403 Forbidden\n"
            f"    [cause]: {gh_msg}\n"
            "}"
        )
        bare_plain_403 = "GitHubFailure: \n403 Forbidden"
        bare_indented_plain_403 = "GitHubFailure: \n  403 Forbidden\n    at failure (file:///driver.mjs:1:1)"
        plain_before_cause = f"GitHubFailure: \n403 Forbidden\n  [cause]: {gh_msg}"
        bare_frames_only = "GitHubFailure: \n    at failure (file:///driver.mjs:1:1)"
        self._write_trace(
            "server.trace.ndjson",
            [
                # (a) First [cause] is 403, second [cause] is GitHubCliTimeoutError (parent + sibling -> 2 WARNs)
                _make_span("GitHubCredentials.get", tag="Failure", cause=gh_msg, trace_id="tid-nc-1", span_id="g0", parent_span_id="p0", end_ns=self._ns(20.0)),
                _make_span("GitHubSourceControlProvider.listByHead", tag="Failure", cause=second_cause_only, trace_id="tid-nc-1", span_id="p0", parent_span_id=None, end_ns=self._ns(20.1)),
                _make_span("GitHubSourceControlProvider.listByHead", tag="Failure", cause=second_cause_only, trace_id="tid-nc-1", span_id="s0", parent_span_id="other", end_ns=self._ns(20.2)),
                # (b) Bare GitHubFailure: followed by plain-text "403 Forbidden" (no [cause]:) as ancestor -> WARN
                _make_span("GitHubCredentials.get", tag="Failure", cause=gh_msg, trace_id="tid-bare-1", span_id="g0", parent_span_id="p0", end_ns=self._ns(21.0)),
                _make_span("GitHubRest.credential", tag="Failure", cause=bare_plain_403, trace_id="tid-bare-1", span_id="p0", parent_span_id=None, end_ns=self._ns(21.1)),
                # (c) Bare GitHubFailure: with indented plain-text + stack frame (no [cause]:) as ancestor -> WARN
                _make_span("GitHubCredentials.get", tag="Failure", cause=gh_msg, trace_id="tid-bare-2", span_id="g0", parent_span_id="p0", end_ns=self._ns(22.0)),
                _make_span("GitHubRest.credential", tag="Failure", cause=bare_indented_plain_403, trace_id="tid-bare-2", span_id="p0", parent_span_id=None, end_ns=self._ns(22.1)),
                # (d) Plain-text line before [cause]: GitHubCliTimeoutError as ancestor -> WARN
                _make_span("GitHubCredentials.get", tag="Failure", cause=gh_msg, trace_id="tid-bare-3", span_id="g0", parent_span_id="p0", end_ns=self._ns(23.0)),
                _make_span("GitHubRest.credential", tag="Failure", cause=plain_before_cause, trace_id="tid-bare-3", span_id="p0", parent_span_id=None, end_ns=self._ns(23.1)),
                # (e) Non-ancestor sibling bare GitHubFailure: with stack frames -> WARN
                _make_span("GitHubCredentials.get", tag="Failure", cause=gh_msg, trace_id="tid-bare-4", span_id="g0", parent_span_id=None, end_ns=self._ns(24.0)),
                _make_span("GitHubRest.credential", tag="Failure", cause=bare_frames_only, trace_id="tid-bare-4", span_id="s0", parent_span_id="other", end_ns=self._ns(24.1)),
                _make_span("GitHubCredentials.get", tag="Success", trace_id="tid-nc-rec", span_id="rec-1", end_ns=self._ns(90.0)),
            ],
        )
        res_nc = self._run_check_traces()
        self.assertEqual(res_nc.status, "WARN")
        # 2 (first-cause) + 3 (bare plain text) + 1 (non-ancestor bare sibling) = 6 WARNs; 5 seed timeouts recovered
        self.assertIn("6 non-success/warning span(s)", res_nc.summary, f"Unexpected: {res_nc}")
        self.assertTrue(any("5 GitHubCredentials.get timeout span(s) subsequently recovered" in d for d in res_nc.details))

        # 6. activeAccount timeouts MUST NOT seed ancestor/sibling suppression (t3-verify:1766-1768):
        self._write_trace(
            "server.trace.ndjson",
            [
                # VcsProcess.run activeAccount timeout under bare GitHubFailure: parent + compatible PR sibling
                _make_span("VcsProcess.run", tag="Failure", cause=active_to, trace_id="tid-aa-seed1", span_id="aa1", parent_span_id="bare1", end_ns=self._ns(20.0)),
                _make_span("GitHubRest.credential", tag="Failure", cause="GitHubFailure: ", trace_id="tid-aa-seed1", span_id="bare1", parent_span_id=None, end_ns=self._ns(20.1)),
                _make_span("PullRequestReadCache.get", tag="Failure", cause=pr_op_ok, trace_id="tid-aa-seed1", span_id="sib1", parent_span_id="other", end_ns=self._ns(20.2)),
                # Standalone GitHubCredentials.activeAccount timeout under bare GitHubFailure: parent
                _make_span("GitHubCredentials.activeAccount", tag="Failure", cause=gh_msg, trace_id="tid-aa-seed2", span_id="aa2", parent_span_id="bare2", end_ns=self._ns(21.0)),
                _make_span("GitHubRest.credential", tag="Failure", cause="GitHubFailure: ", trace_id="tid-aa-seed2", span_id="bare2", parent_span_id=None, end_ns=self._ns(21.1)),
                _make_span("GitHubCredentials.get", tag="Success", trace_id="tid-aa-seed-rec", span_id="rec-1", end_ns=self._ns(90.0)),
            ],
        )
        res_aa_seed = self._run_check_traces()
        self.assertEqual(res_aa_seed.status, "WARN")
        # Both activeAccount spans recover (2), while bare1 + sib1 + bare2 = 3 WARNs!
        self.assertIn("3 non-success/warning span(s)", res_aa_seed.summary, f"Unexpected: {res_aa_seed}")
        self.assertTrue(any("2 GitHubCredentials.get timeout span(s) subsequently recovered" in d for d in res_aa_seed.details))

        # 7. Trace with NO recovered timeout MUST NOT suppress a compatible PullRequestOperationError (t3-verify:2134):
        self._write_trace(
            "server.trace.ndjson",
            [
                # Trace A has a real recovered cold-start timeout (so gh_creds_recovered_ns > end_ns AND recovered_cold_gh_creds_trace_ids is non-empty)
                _make_span("GitHubCredentials.get", tag="Failure", cause=gh_msg, trace_id="tid-has-timeout", span_id="g0", end_ns=self._ns(20.0)),
                # Trace B has NO timeout span at all — only compatible PullRequestOperationError -> MUST WARN!
                _make_span("PullRequestReadCache.get", tag="Failure", cause=pr_op_ok, trace_id="tid-no-timeout", span_id="pr0", end_ns=self._ns(21.0)),
                _make_span("GitHubCredentials.get", tag="Success", trace_id="tid-iso-rec", span_id="rec-1", end_ns=self._ns(90.0)),
            ],
        )
        res_iso = self._run_check_traces()
        self.assertEqual(res_iso.status, "WARN")
        self.assertIn("1 non-success/warning span(s)", res_iso.summary, f"Unexpected: {res_iso}")
        self.assertTrue(any("PullRequestReadCache.get" in d for d in res_iso.details))
        self.assertTrue(any("1 GitHubCredentials.get timeout span(s) subsequently recovered" in d for d in res_iso.details))

    def test_opencode_default_model_1s_timeout_suppressed_only_with_strict_direct_success_parent(
        self,
    ) -> None:
        clean_cause = (
            "InterruptError: All fibers interrupted without error\n"
            "    at GET /api/model/default\n"
            "    at OpenCodeRuntime.loadOpenCode2DirectoryCatalog"
        )
        valid_url = "http://127.0.0.1:32981/api/model/default?location%5Bdirectory%5D=%2Fhome%2Ffrontstreet"
        valid_attrs: dict[str, Any] = {
            "providerInstanceId": "opencode",
            "http.request.method": "GET",
            "url.template": "/api/model/default",
            "url.full": valid_url,
            "url.path": "/api/model/default",
            "url.query": "location%5Bdirectory%5D=%2Fhome%2Ffrontstreet",
            "url.scheme": "http",
            "server.address": "127.0.0.1",
            "server.port": 32981,
        }

        # 1. Positive cases: all 3 verified parent names, cross-rotation (.1 child + active parent),
        #    boot & mid-session timestamps, empty attrs, no-query loopback URL, and ±50ms clock tolerance.
        self._write_trace(
            "server.trace.ndjson.1",
            [
                # (a) Cross-rotation child under OpenCodeRuntime.loadOpenCode2DirectoryCatalog
                _make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id="tid-oc-1", span_id="md-1", parent_span_id="cat-1", end_ns=self._ns(44.180), duration_ms=1014.7, attributes=valid_attrs),
                # (b) Boot child under OpenCodeServerOwner.withServer
                _make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id="tid-oc-1", span_id="md-2", parent_span_id="ws-1", end_ns=self._ns(43.203), duration_ms=1000.6, attributes=valid_attrs),
            ],
            mtime_offset_s=50.0,
        )
        self._write_trace(
            "server.trace.ndjson",
            [
                _make_span("OpenCodeServerOwner.withServer", tag="Success", trace_id="tid-oc-1", span_id="ws-1", end_ns=self._ns(88.505), duration_ms=58754.5),
                _make_span("OpenCodeRuntime.loadOpenCode2DirectoryCatalog", tag="Success", trace_id="tid-oc-1", span_id="cat-1", parent_span_id="ws-1", end_ns=self._ns(88.510), duration_ms=45345.0),
                # (c) Mid-session (+1215s) child under OpenCode2Server.withConnection (external server path) with no-query URL
                _make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id="tid-oc-2", span_id="md-3", parent_span_id="cat-2", end_ns=self._ns(1215.452), duration_ms=1000.7, attributes={"url.full": "http://127.0.0.1:36599/api/model/default", "server.address": "127.0.0.1", "server.port": 36599}),
                _make_span("OpenCode2Server.withConnection", tag="Success", trace_id="tid-oc-2", span_id="cat-2", end_ns=self._ns(1221.369), duration_ms=6917.4),
                # (d) Mid-session child with empty attrs and ±40ms skew around parent bounds (within ±50ms tolerance)
                _make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id="tid-oc-3", span_id="md-4", parent_span_id="cat-3", end_ns=self._ns(1301.040), duration_ms=1080.0, attributes={}),
                _make_span("OpenCodeRuntime.loadOpenCode2DirectoryCatalog", tag="Success", trace_id="tid-oc-3", span_id="cat-3", end_ns=self._ns(1301.000), duration_ms=1000.0),
                # (e) Omitted attributes key + exact duration lower/upper bounds (900ms and 2500ms) -> PASS
                json.dumps({"type": "effect-span", "name": "GET /api/model/default", "traceId": "tid-oc-4", "spanId": "md-5", "parentSpanId": "cat-4", "startTimeUnixNano": str(self._ns(1310.100)), "endTimeUnixNano": str(self._ns(1311.000)), "durationMs": 900.0, "exit": {"_tag": "Interrupted", "cause": clean_cause}}),
                _make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id="tid-oc-4", span_id="md-6", parent_span_id="cat-4", end_ns=self._ns(1314.000), duration_ms=2500.0, attributes=valid_attrs),
                _make_span("OpenCodeRuntime.loadOpenCode2DirectoryCatalog", tag="Success", trace_id="tid-oc-4", span_id="cat-4", end_ns=self._ns(1315.000), duration_ms=6000.0),
            ],
            mtime_offset_s=1320.0,
        )
        res_ok = self._run_check_traces()
        self.assertEqual(res_ok.status, "PASS", f"Expected PASS, got {res_ok}")
        self.assertIn("1 note(s)", res_ok.summary)
        self.assertTrue(
            any(
                "OpenCode note: 6 GET /api/model/default timeout span(s) handled cleanly by readDefaultModel"
                in d
                for d in res_ok.details
            ),
            f"Missing OpenCode info note: {res_ok.details}",
        )
        (self.logs_dir / "server.trace.ndjson.1").unlink()

        # 2. Mid-session OpenCode2Client.usageLimits timeout MUST STILL WARN even alongside a
        #    cleanly suppressed GET /api/model/default!
        usage_cause = "InterruptError: All fibers interrupted without error\n    at GET\n    at OpenCode2Client.usageLimits"
        self._write_trace(
            "server.trace.ndjson",
            [
                _make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id="tid-mix", span_id="md-1", parent_span_id="cat-1", end_ns=self._ns(317.111), duration_ms=1001.2, attributes=valid_attrs),
                _make_span("OpenCodeRuntime.loadOpenCode2DirectoryCatalog", tag="Success", trace_id="tid-mix", span_id="cat-1", end_ns=self._ns(321.258), duration_ms=5147.0),
                _make_span("GET", tag="Interrupted", cause=usage_cause, trace_id="tid-usage", span_id="u-1", parent_span_id="ul-1", end_ns=self._ns(320.489), duration_ms=5000.7, attributes={"url.path": "/api/experimental/usage/limits"}),
                _make_span("OpenCode2Client.usageLimits", tag="Success", trace_id="tid-usage", span_id="ul-1", end_ns=self._ns(320.490), duration_ms=5001.0),
                _make_span("GET", tag="Success", trace_id="tid-usage-rec", span_id="u-rec", end_ns=self._ns(624.892), attributes={"url.path": "/api/experimental/usage/limits", "http.response.status_code": 200}),
            ],
        )
        res_mix = self._run_check_traces()
        self.assertEqual(res_mix.status, "WARN")
        self.assertIn("1 non-success/warning span(s)", res_mix.summary, f"Unexpected: {res_mix}")
        joined_mix = "\n".join(res_mix.details)
        self.assertIn("caught usage timeout OpenCode2Client.usageLimits", joined_mix)
        self.assertIn("OpenCode note: 1 GET /api/model/default timeout span(s) handled cleanly by readDefaultModel", joined_mix)

        # 3. Negative & adversarial cases: EVERY SINGLE ONE must WARN (zero OpenCode notes!).
        neg_lines: list[str] = [
            # (a) Wrong span name (GET /api/model) under valid Success parent at +300s -> WARN
            _make_span("GET /api/model", tag="Interrupted", cause=clean_cause, trace_id="t-wrongname", span_id="c1", parent_span_id="p1", end_ns=self._ns(300.0), duration_ms=1000.0, attributes=valid_attrs),
            _make_span("OpenCodeRuntime.loadOpenCode2DirectoryCatalog", tag="Success", trace_id="t-wrongname", span_id="p1", end_ns=self._ns(302.0), duration_ms=5000.0),
            # (b) Failure exit on GET /api/model/default (even with valid Success parent & loopback attrs) -> WARN
            _make_span("GET /api/model/default", tag="Failure", cause="HttpClientError: StatusCode error (500 GET http://127.0.0.1:32981/api/model/default)", trace_id="t-fail", span_id="c1", parent_span_id="p1", end_ns=self._ns(310.0), duration_ms=1000.0, attributes=valid_attrs),
            _make_span("OpenCodeRuntime.loadOpenCode2DirectoryCatalog", tag="Success", trace_id="t-fail", span_id="p1", end_ns=self._ns(312.0), duration_ms=5000.0),
            # (c) Die exit on GET /api/model/default -> WARN
            _make_span("GET /api/model/default", tag="Die", cause="TypeError: unexpected crash", trace_id="t-die", span_id="c1", parent_span_id="p1", end_ns=self._ns(315.0), duration_ms=1000.0, attributes=valid_attrs),
            _make_span("OpenCodeRuntime.loadOpenCode2DirectoryCatalog", tag="Success", trace_id="t-die", span_id="p1", end_ns=self._ns(317.0), duration_ms=5000.0),
            # (d) Custom / prefix-spoofed / suffix-spoofed interrupt cause -> 3 WARNs
            _make_span("GET /api/model/default", tag="Interrupted", cause="CustomInterrupt: forced", trace_id="t-c1", span_id="c1", parent_span_id="p1", end_ns=self._ns(320.0), duration_ms=1000.0, attributes=valid_attrs),
            _make_span("OpenCodeRuntime.loadOpenCode2DirectoryCatalog", tag="Success", trace_id="t-c1", span_id="p1", end_ns=self._ns(322.0), duration_ms=5000.0),
            _make_span("GET /api/model/default", tag="Interrupted", cause="Wrapped: InterruptError: All fibers interrupted without error", trace_id="t-c2", span_id="c1", parent_span_id="p1", end_ns=self._ns(325.0), duration_ms=1000.0, attributes=valid_attrs),
            _make_span("OpenCodeRuntime.loadOpenCode2DirectoryCatalog", tag="Success", trace_id="t-c2", span_id="p1", end_ns=self._ns(327.0), duration_ms=5000.0),
            _make_span("GET /api/model/default", tag="Interrupted", cause="InterruptError: All fibers interrupted without error trailing", trace_id="t-c3", span_id="c1", parent_span_id="p1", end_ns=self._ns(330.0), duration_ms=1000.0, attributes=valid_attrs),
            _make_span("OpenCodeRuntime.loadOpenCode2DirectoryCatalog", tag="Success", trace_id="t-c3", span_id="p1", end_ns=self._ns(332.0), duration_ms=5000.0),
            # (e) Missing / empty / whitespace / non-string falsy parentSpanId -> 4 WARNs
            _make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id="t-nop1", span_id="c1", parent_span_id=None, end_ns=self._ns(335.0), duration_ms=1000.0, attributes=valid_attrs),
            _make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id="t-nop2", span_id="c1", parent_span_id="", end_ns=self._ns(336.0), duration_ms=1000.0, attributes=valid_attrs),
            _make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id="t-nop3", span_id="c1", parent_span_id="   ", end_ns=self._ns(337.0), duration_ms=1000.0, attributes=valid_attrs),
            json.dumps({"type": "effect-span", "name": "GET /api/model/default", "traceId": "t-nop4", "spanId": "c1", "parentSpanId": 0, "startTimeUnixNano": str(self._ns(337.0)), "endTimeUnixNano": str(self._ns(338.0)), "durationMs": 1000.0, "attributes": valid_attrs, "exit": {"_tag": "Interrupted", "cause": clean_cause}}),
            # (f) Wrong direct Success parent AND grandchild under valid grandparent -> 2 WARNs
            _make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id="t-wrongp", span_id="c1", parent_span_id="p1", end_ns=self._ns(340.0), duration_ms=1000.0, attributes=valid_attrs),
            _make_span("OtherHelper.load", tag="Success", trace_id="t-wrongp", span_id="p1", end_ns=self._ns(342.0), duration_ms=5000.0),
            _make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id="t-grand", span_id="c1", parent_span_id="mid", end_ns=self._ns(345.0), duration_ms=1000.0, attributes=valid_attrs),
            _make_span("OtherHelper.mid", tag="Success", trace_id="t-grand", span_id="mid", parent_span_id="gp", end_ns=self._ns(346.0), duration_ms=4000.0),
            _make_span("OpenCodeRuntime.loadOpenCode2DirectoryCatalog", tag="Success", trace_id="t-grand", span_id="gp", end_ns=self._ns(347.0), duration_ms=6000.0),
            # (g) Failed parent & Interrupted parent -> 4 WARNs (2 children + 2 non-Success parents)
            _make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id="t-failp", span_id="c1", parent_span_id="p1", end_ns=self._ns(350.0), duration_ms=1000.0, attributes=valid_attrs),
            _make_span("OpenCodeRuntime.loadOpenCode2DirectoryCatalog", tag="Failure", cause="OpenCodeRuntimeError: failed", trace_id="t-failp", span_id="p1", end_ns=self._ns(352.0), duration_ms=5000.0),
            _make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id="t-intp", span_id="c1", parent_span_id="p1", end_ns=self._ns(355.0), duration_ms=1000.0, attributes=valid_attrs),
            _make_span("OpenCodeRuntime.loadOpenCode2DirectoryCatalog", tag="Interrupted", cause=clean_cause, trace_id="t-intp", span_id="p1", end_ns=self._ns(357.0), duration_ms=5000.0),
            # (h) Success parent in DIFFERENT traceId -> WARN
            _make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id="t-diff-child", span_id="c1", parent_span_id="shared-p", end_ns=self._ns(360.0), duration_ms=1000.0, attributes=valid_attrs),
            _make_span("OpenCodeRuntime.loadOpenCode2DirectoryCatalog", tag="Success", trace_id="t-diff-parent", span_id="shared-p", end_ns=self._ns(362.0), duration_ms=5000.0),
            # (i) Out-of-bounds / missing / inverted start/end timestamps -> 6 WARNs
            #   i1: child starts >50ms BEFORE parent start (even though child ends inside parent)
            _make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id="t-oob-start", span_id="c1", parent_span_id="p1", end_ns=self._ns(371.0), duration_ms=1200.0, attributes=valid_attrs),
            _make_span("OpenCodeRuntime.loadOpenCode2DirectoryCatalog", tag="Success", trace_id="t-oob-start", span_id="p1", end_ns=self._ns(373.0), duration_ms=3000.0),
            #   i2: child ends >50ms AFTER parent end (even though child starts inside parent)
            _make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id="t-oob-end", span_id="c1", parent_span_id="p1", end_ns=self._ns(383.2), duration_ms=1000.0, attributes=valid_attrs),
            _make_span("OpenCodeRuntime.loadOpenCode2DirectoryCatalog", tag="Success", trace_id="t-oob-end", span_id="p1", end_ns=self._ns(383.0), duration_ms=3000.0),
            #   i3: child missing startTimeUnixNano
            json.dumps({"type": "effect-span", "name": "GET /api/model/default", "traceId": "t-no-cstart", "spanId": "c1", "parentSpanId": "p1", "endTimeUnixNano": str(self._ns(390.0)), "attributes": valid_attrs, "exit": {"_tag": "Interrupted", "cause": clean_cause}}),
            _make_span("OpenCodeRuntime.loadOpenCode2DirectoryCatalog", tag="Success", trace_id="t-no-cstart", span_id="p1", end_ns=self._ns(392.0), duration_ms=5000.0),
            #   i4: child inverted start > end
            json.dumps({"type": "effect-span", "name": "GET /api/model/default", "traceId": "t-inv-child", "spanId": "c1", "parentSpanId": "p1", "startTimeUnixNano": str(self._ns(396.0)), "endTimeUnixNano": str(self._ns(395.0)), "attributes": valid_attrs, "exit": {"_tag": "Interrupted", "cause": clean_cause}}),
            _make_span("OpenCodeRuntime.loadOpenCode2DirectoryCatalog", tag="Success", trace_id="t-inv-child", span_id="p1", end_ns=self._ns(398.0), duration_ms=5000.0),
            #   i5: parent missing startTimeUnixNano
            _make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id="t-no-pstart", span_id="c1", parent_span_id="p1", end_ns=self._ns(400.0), duration_ms=1000.0, attributes=valid_attrs),
            json.dumps({"type": "effect-span", "name": "OpenCodeRuntime.loadOpenCode2DirectoryCatalog", "traceId": "t-no-pstart", "spanId": "p1", "endTimeUnixNano": str(self._ns(402.0)), "attributes": {}, "exit": {"_tag": "Success"}}),
            #   i6: parent inverted start > end
            _make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id="t-inv-parent", span_id="c1", parent_span_id="p1", end_ns=self._ns(405.0), duration_ms=1000.0, attributes=valid_attrs),
            json.dumps({"type": "effect-span", "name": "OpenCodeRuntime.loadOpenCode2DirectoryCatalog", "traceId": "t-inv-parent", "spanId": "p1", "startTimeUnixNano": str(self._ns(408.0)), "endTimeUnixNano": str(self._ns(406.0)), "attributes": {}, "exit": {"_tag": "Success"}}),
            #   i7: parent start_ns == 0 (kills t3-verify:1683 start_ns > 0 mutant)
            _make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id="t-zero-pstart", span_id="c1", parent_span_id="p1", end_ns=self._ns(409.0), duration_ms=1000.0, attributes=valid_attrs),
            json.dumps({"type": "effect-span", "name": "OpenCodeRuntime.loadOpenCode2DirectoryCatalog", "traceId": "t-zero-pstart", "spanId": "p1", "startTimeUnixNano": "0", "endTimeUnixNano": str(self._ns(410.0)), "attributes": {}, "exit": {"_tag": "Success"}}),
        ]

        # (j) Adversarial URL/HTTP attributes -> each MUST WARN (unmasked by unrelated keys)
        bad_attr_cases: list[tuple[str, dict[str, Any]]] = [
            ("non-loopback-url", {**valid_attrs, "url.full": "http://10.0.0.2:32981/api/model/default"}),
            ("localhost-url", {**valid_attrs, "url.full": "http://localhost:32981/api/model/default"}),
            ("userinfo-spoof", {**valid_attrs, "url.full": "http://127.0.0.1:32981@evil.com/api/model/default"}),
            ("https-url", {**valid_attrs, "url.full": "https://127.0.0.1:32981/api/model/default"}),
            ("extra-path", {**valid_attrs, "url.full": "http://127.0.0.1:32981/api/model/default/extra"}),
            ("fragment-url", {**valid_attrs, "url.full": "http://127.0.0.1:32981/api/model/default#frag"}),
            ("leading-zero-port", {"url.full": "http://127.0.0.1:032981/api/model/default"}),
            ("port-overflow", {"url.full": "http://127.0.0.1:70000/api/model/default"}),
            ("empty-url", {**valid_attrs, "url.full": ""}),
            ("none-url", {**valid_attrs, "url.full": None}),
            ("port-mismatch", {**valid_attrs, "server.port": 32982}),
            ("bool-port", {"url.full": "http://127.0.0.1:1/api/model/default", "server.port": True}),
            ("server-port-overflow", {"server.port": 70000}),
            ("server-port-zero", {"server.port": 0}),
            ("non-loopback-addr", {**valid_attrs, "server.address": "10.0.0.2"}),
            ("wrong-method", {**valid_attrs, "http.request.method": "POST"}),
            ("wrong-path", {**valid_attrs, "url.path": "/api/provider"}),
            ("wrong-template", {**valid_attrs, "url.template": "/api/model"}),
            ("wrong-scheme", {**valid_attrs, "url.scheme": "https"}),
        ]
        for idx, (cid, bad_attrs) in enumerate(bad_attr_cases):
            tid = f"t-oc-attr-{cid}"
            t_base = 420.0 + idx * 5.0
            neg_lines.append(
                _make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id=tid, span_id="c1", parent_span_id="p1", end_ns=self._ns(t_base + 1.0), duration_ms=1000.0, attributes=bad_attrs)
            )
            neg_lines.append(
                _make_span("OpenCodeRuntime.loadOpenCode2DirectoryCatalog", tag="Success", trace_id=tid, span_id="p1", end_ns=self._ns(t_base + 3.0), duration_ms=4000.0)
            )

        # (j2) Out-of-bounds child duration (0ms, 50ms, 899ms, 2501ms, 10000ms) + spoofed durationMs -> 6 WARNs
        bad_dur_cases: list[tuple[str, float, float]] = [
            ("0ms", 0.0, 2000.0),
            ("50ms", 50.0, 2000.0),
            ("899ms", 899.0, 2000.0),
            ("2501ms", 2501.0, 5000.0),
            ("10000ms", 10000.0, 12000.0),
        ]
        for idx, (cid, child_dur_ms, parent_dur_ms) in enumerate(bad_dur_cases):
            tid = f"t-oc-dur-{cid}"
            t_end = 560.0 + idx * 20.0
            neg_lines.append(
                _make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id=tid, span_id="c1", parent_span_id="p1", end_ns=self._ns(t_end), duration_ms=child_dur_ms, attributes=valid_attrs)
            )
            neg_lines.append(
                _make_span("OpenCodeRuntime.loadOpenCode2DirectoryCatalog", tag="Success", trace_id=tid, span_id="p1", end_ns=self._ns(t_end + 1.0), duration_ms=parent_dur_ms)
            )
        # Spoofed durationMs=1000.0 while actual (end_ns - start_ns) == 50ms -> MUST WARN
        neg_lines.append(
            json.dumps({"type": "effect-span", "name": "GET /api/model/default", "traceId": "t-oc-dur-spoof", "spanId": "c1", "parentSpanId": "p1", "startTimeUnixNano": str(self._ns(680.0)), "endTimeUnixNano": str(self._ns(680.050)), "durationMs": 1000.0, "attributes": valid_attrs, "exit": {"_tag": "Interrupted", "cause": clean_cause}})
        )
        neg_lines.append(
            _make_span("OpenCodeRuntime.loadOpenCode2DirectoryCatalog", tag="Success", trace_id="t-oc-dur-spoof", span_id="p1", end_ns=self._ns(682.0), duration_ms=4000.0)
        )

        # (j3) Malformed non-dict attributes (None, string, list, int) -> 4 WARNs
        bad_raw_attr_cases: list[tuple[str, Any]] = [
            ("null", None),
            ("str", "nope"),
            ("list", []),
            ("int", 123),
        ]
        for idx, (cid, raw_attrs) in enumerate(bad_raw_attr_cases):
            tid = f"t-oc-rawattr-{cid}"
            t_base = 700.0 + idx * 5.0
            neg_lines.append(
                json.dumps({"type": "effect-span", "name": "GET /api/model/default", "traceId": tid, "spanId": "c1", "parentSpanId": "p1", "startTimeUnixNano": str(self._ns(t_base)), "endTimeUnixNano": str(self._ns(t_base + 1.0)), "durationMs": 1000.0, "attributes": raw_attrs, "exit": {"_tag": "Interrupted", "cause": clean_cause}})
            )
            neg_lines.append(
                _make_span("OpenCodeRuntime.loadOpenCode2DirectoryCatalog", tag="Success", trace_id=tid, span_id="p1", end_ns=self._ns(t_base + 2.0), duration_ms=4000.0)
            )

        self._write_trace("server.trace.ndjson", neg_lines)
        # (k) desktop.trace.ndjson must never suppress -> 1 WARN
        self._write_trace(
            "desktop.trace.ndjson",
            [
                _make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id="t-desk-oc", span_id="c1", parent_span_id="p1", end_ns=self._ns(600.0), duration_ms=1000.0, attributes=valid_attrs),
                _make_span("OpenCodeRuntime.loadOpenCode2DirectoryCatalog", tag="Success", trace_id="t-desk-oc", span_id="p1", end_ns=self._ns(602.0), duration_ms=5000.0),
            ],
        )
        res_neg = self._run_check_traces()
        self.assertEqual(res_neg.status, "WARN")
        # 1 wrongname + 1 fail + 1 die + 3 cause + 4 noparent + 2 wrong/grand + 4 fail/int-parent
        # + 1 diff-trace + 7 oob/missing/inv/zero-pstart + len(bad_attr_cases) + (len(bad_dur_cases) + 1 spoof)
        # + len(bad_raw_attr_cases) + 1 desktop
        expected_neg = 24 + len(bad_attr_cases) + len(bad_dur_cases) + 1 + len(bad_raw_attr_cases) + 1
        self.assertIn(
            f"{expected_neg} non-success/warning span(s)",
            res_neg.summary,
            f"Unexpected summary: {res_neg}",
        )
        self.assertFalse(any("OpenCode note:" in d for d in res_neg.details))

    def test_opencode_default_model_deferred_taint_interaction_with_clean_user_stop(self) -> None:
        clean_cause = "InterruptError: All fibers interrupted without error"
        valid_attrs: dict[str, Any] = {
            "http.request.method": "GET",
            "url.template": "/api/model/default",
            "url.full": "http://127.0.0.1:36599/api/model/default?location%5Bdirectory%5D=%2Fhome%2Ffrontstreet",
            "url.path": "/api/model/default",
            "url.scheme": "http",
            "server.address": "127.0.0.1",
            "server.port": 36599,
        }
        mcp_url = "http://127.0.0.1:44921/exa.language_server_pb.LanguageServerService/GetMcpServerStates"
        agy_attrs = {
            "http.request.method": "POST",
            "url.full": mcp_url,
            "url.path": "/exa.language_server_pb.LanguageServerService/GetMcpServerStates",
            "url.scheme": "http",
            "server.address": "127.0.0.1",
            "server.port": 44921,
            "http.response.status_code": 401,
        }

        # 1. Benign Interrupted GET /api/model/default + clean user-stop AND clean ws.rpc.* cancel
        #    AND benign agy 401 in the SAME trace -> MUST NOT taint -> PASS + both info notes!
        self._write_trace(
            "server.trace.ndjson",
            [
                _make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id="tid-oc-stop", span_id="md1", parent_span_id="cat1", end_ns=self._ns(801.0), duration_ms=1000.5, attributes=valid_attrs),
                _make_span("OpenCodeRuntime.loadOpenCode2DirectoryCatalog", tag="Success", trace_id="tid-oc-stop", span_id="cat1", parent_span_id="e0", end_ns=self._ns(803.0), duration_ms=4000.0),
                _make_span("POST", tag="Failure", cause=f"HttpClientError: StatusCode error (401 POST {mcp_url})", trace_id="tid-oc-stop", span_id="m1", parent_span_id="w1", end_ns=self._ns(803.502), duration_ms=2.0, attributes=agy_attrs),
                _make_span("waitForAntigravityProfileMcpServers", tag="Success", trace_id="tid-oc-stop", span_id="w1", parent_span_id="e0", end_ns=self._ns(803.505), duration_ms=10.0),
                _make_span("EffectOutbox.cancelUnsettled", tag="Success", trace_id="tid-can-1", span_id="can1", end_ns=self._ns(805.0)),
                _make_span("OpenCodeAdapter.startTurn", tag="Interrupted", cause=clean_cause, trace_id="tid-oc-stop", span_id="e1", parent_span_id="e0", end_ns=self._ns(805.4)),
                _make_span("OrchestrationEffectExecutorV2.execute", tag="Interrupted", cause=clean_cause, trace_id="tid-oc-stop", span_id="e0", parent_span_id=None, end_ns=self._ns(805.5)),
                # Also clean ws.rpc.* cancel sharing a trace with a benign GET /api/model/default
                _make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id="tid-oc-ws", span_id="md2", parent_span_id="cat2", end_ns=self._ns(810.0), duration_ms=1000.5, attributes=valid_attrs),
                _make_span("OpenCodeServerOwner.withServer", tag="Success", trace_id="tid-oc-ws", span_id="cat2", parent_span_id="ws0", end_ns=self._ns(811.0), duration_ms=2000.0),
                _make_span("ws.rpc.orchestration.getWorkspace", tag="Interrupted", cause=clean_cause, trace_id="tid-oc-ws", span_id="ws0", parent_span_id=None, end_ns=self._ns(812.0), attributes={"rpc.transport": "websocket"}),
            ],
        )
        res_clean = self._run_check_traces()
        self.assertEqual(res_clean.status, "PASS", f"Expected PASS, got {res_clean}")
        joined_clean = "\n".join(res_clean.details)
        self.assertIn("Antigravity note: 1 agy 401 GetMcpServerStates", joined_clean)
        self.assertIn("OpenCode note: 2 GET /api/model/default timeout span(s) handled cleanly by readDefaultModel", joined_clean)

        # 2. Failure on GET /api/model/default (even with Success parent) + clean user-stop in SAME trace
        #    MUST taint the trace -> BOTH Failure AND user-stop WARN!
        self._write_trace(
            "server.trace.ndjson",
            [
                _make_span("GET /api/model/default", tag="Failure", cause="HttpClientError: StatusCode error (500 GET http://127.0.0.1:36599/api/model/default)", trace_id="tid-oc-fail-stop", span_id="md1", parent_span_id="cat1", end_ns=self._ns(820.0), duration_ms=50.0, attributes=valid_attrs),
                _make_span("OpenCodeRuntime.loadOpenCode2DirectoryCatalog", tag="Success", trace_id="tid-oc-fail-stop", span_id="cat1", parent_span_id="e0", end_ns=self._ns(821.0), duration_ms=2000.0),
                _make_span("EffectOutbox.cancelUnsettled", tag="Success", trace_id="tid-can-2", span_id="can2", end_ns=self._ns(822.0)),
                _make_span("OrchestrationEffectExecutorV2.execute", tag="Interrupted", cause=clean_cause, trace_id="tid-oc-fail-stop", span_id="e0", parent_span_id=None, end_ns=self._ns(822.5)),
            ],
        )
        res_fail = self._run_check_traces()
        self.assertEqual(res_fail.status, "WARN")
        self.assertIn("2 non-success/warning span(s)", res_fail.summary, f"Unexpected: {res_fail}")
        self.assertFalse(any("OpenCode note:" in d for d in res_fail.details))

        # 3. Interrupted GET /api/model/default whose parent FAILED + clean user-stop in SAME trace
        #    MUST taint the trace -> ALL 3 WARN!
        self._write_trace(
            "server.trace.ndjson",
            [
                _make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id="tid-oc-badp-stop", span_id="md1", parent_span_id="cat1", end_ns=self._ns(830.0), duration_ms=1000.5, attributes=valid_attrs),
                _make_span("OpenCodeRuntime.loadOpenCode2DirectoryCatalog", tag="Failure", cause="OpenCodeRuntimeError: failed", trace_id="tid-oc-badp-stop", span_id="cat1", parent_span_id="e0", end_ns=self._ns(831.0), duration_ms=2000.0),
                _make_span("EffectOutbox.cancelUnsettled", tag="Success", trace_id="tid-can-3", span_id="can3", end_ns=self._ns(832.0)),
                _make_span("OrchestrationEffectExecutorV2.execute", tag="Interrupted", cause=clean_cause, trace_id="tid-oc-badp-stop", span_id="e0", parent_span_id=None, end_ns=self._ns(832.5)),
            ],
        )
        res_badp = self._run_check_traces()
        self.assertEqual(res_badp.status, "WARN")
        self.assertIn("3 non-success/warning span(s)", res_badp.summary, f"Unexpected: {res_badp}")
        self.assertFalse(any("OpenCode note:" in d for d in res_badp.details))

    def test_opencode_default_model_patched_duration_bounds_and_fail_closed(self) -> None:
        # Preserve backwards-compatible module constants for upstream 1s default window.
        self.assertEqual(t3v.OPENCODE_DEFAULT_MODEL_MIN_DURATION_NS, 900_000_000)
        self.assertEqual(t3v.OPENCODE_DEFAULT_MODEL_MAX_DURATION_NS, 2_500_000_000)

        clean_cause = (
            "InterruptError: All fibers interrupted without error\n"
            "    at GET /api/model/default\n"
            "    at OpenCodeServerOwner.withServer"
        )
        valid_attrs: dict[str, Any] = {
            "providerInstanceId": "opencode",
            "http.request.method": "GET",
            "url.template": "/api/model/default",
            "url.full": "http://127.0.0.1:33271/api/model/default?location%5Bdirectory%5D=%2Fhome%2Ffrontstreet",
            "url.path": "/api/model/default",
            "url.scheme": "http",
            "server.address": "127.0.0.1",
            "server.port": 33271,
        }

        def _run_with_env(
            *,
            applied_patches: set[str] | None,
            runtime_env: dict[str, str] | None,
        ) -> Any:
            with (
                mock.patch.object(t3v, "LOGS", self.logs_dir),
                mock.patch.object(t3v, "CACHES", self.caches_dir),
                mock.patch.object(t3v, "HOME", self.tmp_root),
                mock.patch.object(t3v, "USERDATA", self.tmp_root / "userdata"),
                mock.patch.object(
                    t3v, "read_runtime_probe_env", return_value=(runtime_env or {}, "server_proc")
                ),
                mock.patch.dict(os.environ, {}, clear=False),
            ):
                for key in t3v.PROVIDER_PROBE_ENV_KEYS.values():
                    os.environ.pop(key, None)
                return t3v.check_traces(
                    self.runtime,
                    server_alive=True,
                    server_healthy=True,
                    applied_patches=applied_patches,
                )

        # 1. Helper math parity with packages/provider-opencode/src/server/openCode2Catalog.ts:
        #    <= 5000ms -> 1000ms; 5001 -> 2000ms; 6000 -> 2500ms; 15000 -> 7000ms;
        #    21000 / 60000 / 2147483647 -> 10000ms; > 2147483647 -> 1000ms;
        #    unpatched / None / legacy local-cold-start-probes -> 1000ms.
        bound_cases: list[tuple[set[str] | None, dict[str, str], int, int, int]] = [
            (None, {"T3CODE_OPENCODE_PROBE_TIMEOUT_MS": "60000"}, 1_000, 900_000_000, 2_500_000_000),
            (set(), {"T3CODE_OPENCODE_PROBE_TIMEOUT_MS": "60000"}, 1_000, 900_000_000, 2_500_000_000),
            ({"pr-50251"}, {"T3CODE_OPENCODE_PROBE_TIMEOUT_MS": "60000"}, 1_000, 900_000_000, 2_500_000_000),
            ({"local-cold-start-probes"}, {"T3CODE_OPENCODE_PROBE_TIMEOUT_MS": "60000"}, 1_000, 900_000_000, 2_500_000_000),
            ({"local-opencode-cold-start"}, {}, 1_000, 900_000_000, 2_500_000_000),
            ({"local-opencode-cold-start"}, {"T3CODE_OPENCODE_PROBE_TIMEOUT_MS": "4000"}, 1_000, 900_000_000, 2_500_000_000),
            ({"local-opencode-cold-start"}, {"T3CODE_OPENCODE_PROBE_TIMEOUT_MS": "5000"}, 1_000, 900_000_000, 2_500_000_000),
            ({"local-opencode-cold-start"}, {"T3CODE_OPENCODE_PROBE_TIMEOUT_MS": "5001"}, 2_000, 1_900_000_000, 3_500_000_000),
            ({"local-opencode-cold-start"}, {"T3CODE_OPENCODE_PROBE_TIMEOUT_MS": "6000"}, 2_500, 2_400_000_000, 4_000_000_000),
            ({"local-opencode-cold-start"}, {"T3CODE_OPENCODE_PROBE_TIMEOUT_MS": "15000"}, 7_000, 6_900_000_000, 8_500_000_000),
            ({"local-opencode-cold-start"}, {"T3CODE_OPENCODE_PROBE_TIMEOUT_MS": "21000"}, 10_000, 9_900_000_000, 11_500_000_000),
            ({"local-opencode-cold-start"}, {"T3CODE_OPENCODE_PROBE_TIMEOUT_MS": "60000"}, 10_000, 9_900_000_000, 11_500_000_000),
            ({"local-opencode-cold-start"}, {"T3CODE_OPENCODE_PROBE_TIMEOUT_MS": "2147483647"}, 10_000, 9_900_000_000, 11_500_000_000),
            ({"local-opencode-cold-start"}, {"T3CODE_OPENCODE_PROBE_TIMEOUT_MS": "2147483648"}, 1_000, 900_000_000, 2_500_000_000),
            ({"local-opencode-cold-start"}, {"T3CODE_OPENCODE_PROBE_TIMEOUT_MS": "9" * 5000}, 1_000, 900_000_000, 2_500_000_000),
        ]
        for patches, env_map, exp_ms, exp_min_ns, exp_max_ns in bound_cases:
            with (
                mock.patch.object(t3v, "USERDATA", self.tmp_root / "userdata"),
                mock.patch.object(
                    t3v, "read_runtime_probe_env", return_value=(env_map, "server_proc")
                ),
                mock.patch.dict(os.environ, {}, clear=False),
            ):
                os.environ.pop("T3CODE_OPENCODE_PROBE_TIMEOUT_MS", None)
                got = t3v._opencode_default_model_timeout_bounds_ns(self.runtime, patches)
            self.assertEqual(
                got,
                (exp_ms, exp_min_ns, exp_max_ns),
                f"Bounds mismatch for patches={patches!r}, env={env_map!r}: got {got}",
            )

        # 2. Live-shape patched 60s override -> 10s readDefaultModel timeout ([9900ms, 11500ms])
        #    under OpenCodeServerOwner.withServer Success (matching live span 30492b77 at +21s
        #    and mid-session spans) -> PASS + accurate OpenCode note for local-opencode-cold-start.
        self._write_trace(
            "server.trace.ndjson",
            [
                _make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id="tid-live-10s", span_id="30492b77", parent_span_id="874bead2", end_ns=self._ns(21.1), duration_ms=10000.27, attributes=valid_attrs),
                _make_span("OpenCodeServerOwner.withServer", tag="Success", trace_id="tid-live-10s", span_id="874bead2", end_ns=self._ns(50.4), duration_ms=46103.0),
                # Exact lower (9900ms) and upper (11500ms) boundaries mid-session
                _make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id="tid-edges", span_id="e-lo", parent_span_id="p-edges", end_ns=self._ns(510.0), duration_ms=9900.0, attributes=valid_attrs),
                _make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id="tid-edges", span_id="e-hi", parent_span_id="p-edges", end_ns=self._ns(522.0), duration_ms=11500.0, attributes=valid_attrs),
                _make_span("OpenCodeRuntime.loadOpenCode2DirectoryCatalog", tag="Success", trace_id="tid-edges", span_id="p-edges", end_ns=self._ns(525.0), duration_ms=30000.0),
            ],
        )
        res_patched = _run_with_env(
            applied_patches={"local-opencode-cold-start"},
            runtime_env={"T3CODE_OPENCODE_PROBE_TIMEOUT_MS": "60000"},
        )
        self.assertEqual(res_patched.status, "PASS", f"Expected PASS for local-opencode-cold-start, got {res_patched}")
        self.assertTrue(
            any(
                "OpenCode note: 3 GET /api/model/default timeout span(s) handled cleanly by readDefaultModel"
                in d
                for d in res_patched.details
            ),
            f"Missing OpenCode note: {res_patched.details}",
        )

        # 3. Intermediate patched values (6000 -> 2500ms [2400..4000], 15000 -> 7000ms [6900..8500])
        #    accept in-window durations and reject just outside lower/upper bounds.
        for raw_ms, ok_durs, bad_durs in (
            ("6000", (2400.0, 2500.5, 4000.0), (1000.0, 2399.0, 4001.0)),
            ("15000", (6900.0, 7000.4, 8500.0), (1000.0, 6899.0, 8501.0, 10000.0)),
        ):
            ok_lines: list[str] = []
            for idx, dur in enumerate(ok_durs):
                tid = f"tid-ok-{raw_ms}-{idx}"
                t_end = 400.0 + idx * 30.0
                ok_lines.append(_make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id=tid, span_id="c1", parent_span_id="p1", end_ns=self._ns(t_end), duration_ms=dur, attributes=valid_attrs))
                ok_lines.append(_make_span("OpenCodeRuntime.loadOpenCode2DirectoryCatalog", tag="Success", trace_id=tid, span_id="p1", end_ns=self._ns(t_end + 1.0), duration_ms=dur + 2000.0))
            self._write_trace("server.trace.ndjson", ok_lines)
            res_mid_ok = _run_with_env(
                applied_patches={"local-opencode-cold-start"},
                runtime_env={"T3CODE_OPENCODE_PROBE_TIMEOUT_MS": raw_ms},
            )
            self.assertEqual(res_mid_ok.status, "PASS", f"Expected PASS for {raw_ms}ms in-window, got {res_mid_ok}")

            bad_lines: list[str] = []
            for idx, dur in enumerate(bad_durs):
                tid = f"tid-bad-{raw_ms}-{idx}"
                t_end = 600.0 + idx * 30.0
                bad_lines.append(_make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id=tid, span_id="c1", parent_span_id="p1", end_ns=self._ns(t_end), duration_ms=dur, attributes=valid_attrs))
                bad_lines.append(_make_span("OpenCodeRuntime.loadOpenCode2DirectoryCatalog", tag="Success", trace_id=tid, span_id="p1", end_ns=self._ns(t_end + 1.0), duration_ms=dur + 2000.0))
            self._write_trace("server.trace.ndjson", bad_lines)
            res_mid_bad = _run_with_env(
                applied_patches={"local-opencode-cold-start"},
                runtime_env={"T3CODE_OPENCODE_PROBE_TIMEOUT_MS": raw_ms},
            )
            self.assertEqual(res_mid_bad.status, "WARN", f"Expected WARN for {raw_ms}ms out-of-window, got {res_mid_bad}")
            self.assertIn(f"{len(bad_durs)} non-success/warning span(s)", res_mid_bad.summary)
            self.assertFalse(any("OpenCode note:" in d for d in res_mid_bad.details))

        # 4. When patched at 60s (expected 10s), too-short (200ms, 1000ms, 9899ms) and too-long
        #    (11501ms, 20000ms) interrupts MUST WARN even with valid Success parent & bounds.
        oob_patched_lines: list[str] = []
        for idx, dur in enumerate((200.0, 1000.0, 9899.0, 11501.0, 20000.0)):
            tid = f"tid-60s-bad-{idx}"
            t_end = 700.0 + idx * 30.0
            oob_patched_lines.append(_make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id=tid, span_id="c1", parent_span_id="p1", end_ns=self._ns(t_end), duration_ms=dur, attributes=valid_attrs))
            oob_patched_lines.append(_make_span("OpenCodeServerOwner.withServer", tag="Success", trace_id=tid, span_id="p1", end_ns=self._ns(t_end + 1.0), duration_ms=dur + 5000.0))
        self._write_trace("server.trace.ndjson", oob_patched_lines)
        res_60s_bad = _run_with_env(
            applied_patches={"local-opencode-cold-start"},
            runtime_env={"T3CODE_OPENCODE_PROBE_TIMEOUT_MS": "60000"},
        )
        self.assertEqual(res_60s_bad.status, "WARN")
        self.assertIn("5 non-success/warning span(s)", res_60s_bad.summary, f"Unexpected: {res_60s_bad}")
        self.assertFalse(any("OpenCode note:" in d for d in res_60s_bad.details))

        # 5. Fail-closed cases for a 10s span: applied_patches=None, unpatched set(), missing/<=5s env,
        #    and >int32 overflow ("2147483648") MUST ALL reject 10s and still accept 1s!
        self._write_trace(
            "server.trace.ndjson",
            [
                _make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id="tid-fc-10s", span_id="c1", parent_span_id="p1", end_ns=self._ns(300.0), duration_ms=10000.3, attributes=valid_attrs),
                _make_span("OpenCodeServerOwner.withServer", tag="Success", trace_id="tid-fc-10s", span_id="p1", end_ns=self._ns(305.0), duration_ms=20000.0),
            ],
        )
        for patches, env_map in (
            (None, {"T3CODE_OPENCODE_PROBE_TIMEOUT_MS": "60000"}),
            (set(), {"T3CODE_OPENCODE_PROBE_TIMEOUT_MS": "60000"}),
            ({"pr-50251"}, {"T3CODE_OPENCODE_PROBE_TIMEOUT_MS": "60000"}),
            ({"local-cold-start-probes"}, {"T3CODE_OPENCODE_PROBE_TIMEOUT_MS": "60000"}),
            ({"local-opencode-cold-start"}, {}),
            ({"local-opencode-cold-start"}, {"T3CODE_OPENCODE_PROBE_TIMEOUT_MS": "5000"}),
            ({"local-opencode-cold-start"}, {"T3CODE_OPENCODE_PROBE_TIMEOUT_MS": "2147483648"}),
        ):
            res_fc = _run_with_env(applied_patches=patches, runtime_env=env_map)
            self.assertEqual(res_fc.status, "WARN", f"Expected fail-closed WARN for patches={patches!r}, env={env_map!r}, got {res_fc}")
            self.assertIn("1 non-success/warning span(s)", res_fc.summary)
            self.assertFalse(any("OpenCode note:" in d for d in res_fc.details))

        # 6. Overflow env ("2147483648") with patched server falls back to 1s (accepts 1000ms),
        #    while exact int32 max ("2147483647") caps at 10s (accepts 10000ms).
        self._write_trace(
            "server.trace.ndjson",
            [
                _make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id="tid-ovf-1s", span_id="c1", parent_span_id="p1", end_ns=self._ns(300.0), duration_ms=1000.5, attributes=valid_attrs),
                _make_span("OpenCodeServerOwner.withServer", tag="Success", trace_id="tid-ovf-1s", span_id="p1", end_ns=self._ns(302.0), duration_ms=5000.0),
            ],
        )
        res_ovf_1s = _run_with_env(
            applied_patches={"local-opencode-cold-start"},
            runtime_env={"T3CODE_OPENCODE_PROBE_TIMEOUT_MS": "2147483648"},
        )
        self.assertEqual(res_ovf_1s.status, "PASS", f"Expected 1s PASS on int32 overflow fallback, got {res_ovf_1s}")

        self._write_trace(
            "server.trace.ndjson",
            [
                _make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id="tid-max32-10s", span_id="c1", parent_span_id="p1", end_ns=self._ns(300.0), duration_ms=10000.5, attributes=valid_attrs),
                _make_span("OpenCodeServerOwner.withServer", tag="Success", trace_id="tid-max32-10s", span_id="p1", end_ns=self._ns(305.0), duration_ms=20000.0),
            ],
        )
        res_max32 = _run_with_env(
            applied_patches={"local-opencode-cold-start"},
            runtime_env={"T3CODE_OPENCODE_PROBE_TIMEOUT_MS": "2147483647"},
        )
        self.assertEqual(res_max32.status, "PASS", f"Expected 10s PASS at exact int32 max, got {res_max32}")

        # 7. Patched 10s span MUST STILL enforce parent Success + timestamp bounds (non-Success parent
        #    and >50ms outside parent bounds -> WARN).
        self._write_trace(
            "server.trace.ndjson",
            [
                _make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id="tid-10s-oob", span_id="c1", parent_span_id="p1", end_ns=self._ns(400.200), duration_ms=10000.0, attributes=valid_attrs),
                _make_span("OpenCodeServerOwner.withServer", tag="Success", trace_id="tid-10s-oob", span_id="p1", end_ns=self._ns(400.000), duration_ms=15000.0),
                _make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id="tid-10s-failp", span_id="c2", parent_span_id="p2", end_ns=self._ns(430.0), duration_ms=10000.0, attributes=valid_attrs),
                _make_span("OpenCodeServerOwner.withServer", tag="Failure", cause="OpenCodeRuntimeError: dead", trace_id="tid-10s-failp", span_id="p2", end_ns=self._ns(431.0), duration_ms=15000.0),
            ],
        )
        res_bounds_neg = _run_with_env(
            applied_patches={"local-opencode-cold-start"},
            runtime_env={"T3CODE_OPENCODE_PROBE_TIMEOUT_MS": "60000"},
        )
        self.assertEqual(res_bounds_neg.status, "WARN")
        self.assertIn("3 non-success/warning span(s)", res_bounds_neg.summary, f"Unexpected: {res_bounds_neg}")
        self.assertFalse(any("OpenCode note:" in d for d in res_bounds_neg.details))

        # 8. Identity/conflict & durationMs hardening:
        #    (a) Omitted durationMs with valid start/end passes cleanly.
        self._write_trace(
            "server.trace.ndjson",
            [
                json.dumps({
                    "type": "effect-span",
                    "name": "GET /api/model/default",
                    "traceId": "tid-nodur-ok",
                    "spanId": "c1",
                    "parentSpanId": "p1",
                    "startTimeUnixNano": str(self._ns(500.0)),
                    "endTimeUnixNano": str(self._ns(501.0)),
                    "attributes": valid_attrs,
                    "exit": {"_tag": "Interrupted", "cause": clean_cause},
                }),
                _make_span("OpenCodeServerOwner.withServer", tag="Success", trace_id="tid-nodur-ok", span_id="p1", end_ns=self._ns(502.0), duration_ms=5000.0),
            ],
        )
        res_nodur = _run_with_env(applied_patches=None, runtime_env={})
        self.assertEqual(res_nodur.status, "PASS", f"Expected PASS when durationMs omitted, got {res_nodur}")

        #    (b) Every conflicting/missing identity or negative/corrupt/mismatched durationMs MUST WARN
        #        WITH the rescan ACTUALLY executing (spy asserts _open_trace_files_for_session called 2x!).
        #        (Missing-endTimeUnixNano cases are tested in their own separate files below so they
        #        never set Pass-1 corrupt_lines and vacuously skip the rescan.)
        conflict_lines: list[str] = [
            # Empty / missing / whitespace spanId -> 3 WARNs
            _make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id="t-nosid1", span_id="", parent_span_id="p1", end_ns=self._ns(510.0), duration_ms=1000.0, attributes=valid_attrs),
            _make_span("OpenCodeServerOwner.withServer", tag="Success", trace_id="t-nosid1", span_id="p1", end_ns=self._ns(511.0), duration_ms=4000.0),
            _make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id="t-nosid2", span_id="   ", parent_span_id="p1", end_ns=self._ns(515.0), duration_ms=1000.0, attributes=valid_attrs),
            _make_span("OpenCodeServerOwner.withServer", tag="Success", trace_id="t-nosid2", span_id="p1", end_ns=self._ns(516.0), duration_ms=4000.0),
            json.dumps({"type": "effect-span", "name": "GET /api/model/default", "traceId": "t-nosid3", "parentSpanId": "p1", "startTimeUnixNano": str(self._ns(519.0)), "endTimeUnixNano": str(self._ns(520.0)), "durationMs": 1000.0, "attributes": valid_attrs, "exit": {"_tag": "Interrupted", "cause": clean_cause}}),
            _make_span("OpenCodeServerOwner.withServer", tag="Success", trace_id="t-nosid3", span_id="p1", end_ns=self._ns(521.0), duration_ms=4000.0),
            # Self-parenting spanId == parentSpanId -> 1 WARN
            _make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id="t-selfp", span_id="same-id", parent_span_id="same-id", end_ns=self._ns(525.0), duration_ms=1000.0, attributes=valid_attrs),
            _make_span("OpenCodeServerOwner.withServer", tag="Success", trace_id="t-selfp", span_id="same-id", end_ns=self._ns(526.0), duration_ms=4000.0),
            # Duplicate Interrupted child (trace_id, span_id) -> 2 WARNs
            _make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id="t-dupc", span_id="dup-c", parent_span_id="p1", end_ns=self._ns(530.0), duration_ms=1000.0, attributes=valid_attrs),
            _make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id="t-dupc", span_id="dup-c", parent_span_id="p1", end_ns=self._ns(531.0), duration_ms=1000.0, attributes=valid_attrs),
            _make_span("OpenCodeServerOwner.withServer", tag="Success", trace_id="t-dupc", span_id="p1", end_ns=self._ns(532.0), duration_ms=5000.0),
            # Duplicate Success catalog parent (first narrow, second wide -> must fail closed, not last-write-wins) -> 1 WARN
            _make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id="t-dupp", span_id="c1", parent_span_id="dup-p", end_ns=self._ns(540.0), duration_ms=1000.0, attributes=valid_attrs),
            _make_span("OpenCodeServerOwner.withServer", tag="Success", trace_id="t-dupp", span_id="dup-p", end_ns=self._ns(535.0), duration_ms=1000.0),
            _make_span("OpenCodeServerOwner.withServer", tag="Success", trace_id="t-dupp", span_id="dup-p", end_ns=self._ns(545.0), duration_ms=10000.0),
            # Colliding Success + Failure parent with same (trace_id, parent_span_id) -> 2 WARNs (child + Failure parent)
            _make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id="t-col-pf", span_id="c1", parent_span_id="col-p", end_ns=self._ns(550.0), duration_ms=1000.0, attributes=valid_attrs),
            _make_span("OpenCodeServerOwner.withServer", tag="Failure", cause="OpenCodeRuntimeError: failed", trace_id="t-col-pf", span_id="col-p", end_ns=self._ns(551.0), duration_ms=4000.0),
            _make_span("OpenCodeServerOwner.withServer", tag="Success", trace_id="t-col-pf", span_id="col-p", end_ns=self._ns(552.0), duration_ms=5000.0),
            # Colliding valid Success + invalid-start Success parent -> 1 WARN
            _make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id="t-col-pinv", span_id="c1", parent_span_id="col-pinv", end_ns=self._ns(560.0), duration_ms=1000.0, attributes=valid_attrs),
            _make_span("OpenCodeServerOwner.withServer", tag="Success", trace_id="t-col-pinv", span_id="col-pinv", end_ns=self._ns(562.0), duration_ms=5000.0),
            json.dumps({"type": "effect-span", "name": "OpenCodeServerOwner.withServer", "traceId": "t-col-pinv", "spanId": "col-pinv", "endTimeUnixNano": str(self._ns(562.0)), "exit": {"_tag": "Success"}, "attributes": {}}),
            # Astra repro 1: colliding parent with exit: {} + valid Success parent -> 1 WARN
            _make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id="t-col-emptyexit", span_id="c1", parent_span_id="p-empty", end_ns=self._ns(568.0), duration_ms=1000.0, attributes=valid_attrs),
            json.dumps({"type": "effect-span", "name": "OpenCodeServerOwner.withServer", "traceId": "t-col-emptyexit", "spanId": "p-empty", "startTimeUnixNano": str(self._ns(566.0)), "endTimeUnixNano": str(self._ns(569.0)), "exit": {}, "attributes": {}}),
            _make_span("OpenCodeServerOwner.withServer", tag="Success", trace_id="t-col-emptyexit", span_id="p-empty", end_ns=self._ns(569.5), duration_ms=5000.0),
            # Astra repro 2: unrelated-name fast-pathed Success span sharing parent (traceId, spanId) -> 1 WARN
            _make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id="t-col-unrel", span_id="c1", parent_span_id="p-unrel", end_ns=self._ns(572.0), duration_ms=1000.0, attributes=valid_attrs),
            _make_span("UnrelatedFastPath.op", tag="Success", trace_id="t-col-unrel", span_id="p-unrel", end_ns=self._ns(573.0), duration_ms=500.0),
            _make_span("OpenCodeServerOwner.withServer", tag="Success", trace_id="t-col-unrel", span_id="p-unrel", end_ns=self._ns(573.5), duration_ms=5000.0),
            # Astra repro 3: same-ID child with fast-pathed Success -> 1 WARN
            _make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id="t-col-csucc", span_id="c-succ", parent_span_id="p1", end_ns=self._ns(576.0), duration_ms=1000.0, attributes=valid_attrs),
            _make_span("GET /api/model/default", tag="Success", trace_id="t-col-csucc", span_id="c-succ", parent_span_id="p1", end_ns=self._ns(576.1), duration_ms=50.0),
            _make_span("OpenCodeServerOwner.withServer", tag="Success", trace_id="t-col-csucc", span_id="p1", end_ns=self._ns(577.0), duration_ms=5000.0),
            # Bonus: \u-escaped traceId colliding parent -> 1 WARN
            _make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id="t-col-uesc", span_id="c1", parent_span_id="p-uesc", end_ns=self._ns(584.0), duration_ms=1000.0, attributes=valid_attrs),
            '{"type":"effect-span","name":"OtherOp","traceId":"\\u0074-col-uesc","spanId":"p-uesc","startTimeUnixNano":"' + str(self._ns(583.0)) + '","endTimeUnixNano":"' + str(self._ns(585.0)) + '","exit":{"_tag":"Success"},"attributes":{}}',
            _make_span("OpenCodeServerOwner.withServer", tag="Success", trace_id="t-col-uesc", span_id="p-uesc", end_ns=self._ns(585.5), duration_ms=5000.0),
            # Bonus: \/-escaped traceId colliding parent (caught because rescan parses every line without prefilter skip) -> 1 WARN
            _make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id="t/col-slash", span_id="c1", parent_span_id="p-slash", end_ns=self._ns(588.0), duration_ms=1000.0, attributes=valid_attrs),
            '{"type":"effect-span","name":"OtherOp","traceId":"t\\/col-slash","spanId":"p-slash","startTimeUnixNano":"' + str(self._ns(587.0)) + '","endTimeUnixNano":"' + str(self._ns(589.0)) + '","exit":{"_tag":"Success"},"attributes":{}}',
            _make_span("OpenCodeServerOwner.withServer", tag="Success", trace_id="t/col-slash", span_id="p-slash", end_ns=self._ns(589.5), duration_ms=5000.0),
        ]
        # Negative, corrupt, huge-int, huge-float, non-numeric, or mismatched durationMs values -> 10 WARNs
        bad_dur_ms_vals: list[tuple[str, Any]] = [
            ("neg", -10.0),
            ("null", None),
            ("bool", True),
            ("str", "1000"),
            ("short", 50.0),
            ("huge", 50000.0),
            ("drift", 1500.0),
            ("huge-pos-int", 10**400),
            ("huge-neg-int", -(10**400)),
            ("huge-float", 1e308),
        ]
        for idx, (cid, bad_dms) in enumerate(bad_dur_ms_vals):
            tid = f"t-bad-dms-{cid}"
            t_base = 600.0 + idx * 5.0
            conflict_lines.append(
                json.dumps({
                    "type": "effect-span",
                    "name": "GET /api/model/default",
                    "traceId": tid,
                    "spanId": "c1",
                    "parentSpanId": "p1",
                    "startTimeUnixNano": str(self._ns(t_base)),
                    "endTimeUnixNano": str(self._ns(t_base + 1.0)),
                    "durationMs": bad_dms,
                    "attributes": valid_attrs,
                    "exit": {"_tag": "Interrupted", "cause": clean_cause},
                })
            )
            conflict_lines.append(
                _make_span("OpenCodeServerOwner.withServer", tag="Success", trace_id=tid, span_id="p1", end_ns=self._ns(t_base + 2.0), duration_ms=4000.0)
            )
        self._write_trace("server.trace.ndjson", conflict_lines)
        with mock.patch.object(
            t3v, "_open_trace_files_for_session", wraps=t3v._open_trace_files_for_session
        ) as open_spy:
            res_conf = _run_with_env(applied_patches=None, runtime_env={})
        # 2 server opens (Pass 1 + oc_dm rescan) + 1 desktop open (no desktop file, returns empty) = 3 total;
        # specifically assert server.trace.ndjson was opened TWICE!
        server_opens = [c for c in open_spy.call_args_list if c.args and c.args[0] == "server.trace.ndjson"]
        self.assertEqual(len(server_opens), 2, f"Block 8(b) MUST execute oc_dm rescan; opens={open_spy.call_args_list}")
        self.assertEqual(res_conf.status, "WARN")
        expected_conf = 3 + 1 + 2 + 1 + 2 + 1 + 5 + len(bad_dur_ms_vals)
        self.assertIn(f"{expected_conf} non-success/warning span(s)", res_conf.summary, f"Unexpected: {res_conf}")
        self.assertFalse(any("OpenCode note:" in d for d in res_conf.details))

        #    (b2) Missing-endTimeUnixNano colliding parent & colliding child Failure in separate files -> WARN.
        for label_noend, noend_lines in (
            (
                "parent-missing-end",
                [
                    _make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id="t-col-pnoend", span_id="c1", parent_span_id="col-pnoend", end_ns=self._ns(565.0), duration_ms=1000.0, attributes=valid_attrs),
                    json.dumps({"type": "effect-span", "name": "OpenCodeServerOwner.withServer", "traceId": "t-col-pnoend", "spanId": "col-pnoend", "startTimeUnixNano": str(self._ns(563.0)), "exit": {"_tag": "Success"}, "attributes": {}}),
                    _make_span("OpenCodeServerOwner.withServer", tag="Success", trace_id="t-col-pnoend", span_id="col-pnoend", end_ns=self._ns(567.0), duration_ms=5000.0),
                ],
            ),
            (
                "child-fail-missing-end",
                [
                    _make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id="t-col-cfailnoend", span_id="c-fnoe", parent_span_id="p1", end_ns=self._ns(580.0), duration_ms=1000.0, attributes=valid_attrs),
                    json.dumps({"type": "effect-span", "name": "GET /api/model/default", "traceId": "t-col-cfailnoend", "spanId": "c-fnoe", "parentSpanId": "p1", "exit": {"_tag": "Failure", "cause": "Boom"}, "attributes": {}}),
                    _make_span("OpenCodeServerOwner.withServer", tag="Success", trace_id="t-col-cfailnoend", span_id="p1", end_ns=self._ns(581.0), duration_ms=5000.0),
                ],
            ),
        ):
            self._write_trace("server.trace.ndjson", noend_lines)
            res_ne = _run_with_env(applied_patches=None, runtime_env={})
            self.assertEqual(res_ne.status, "WARN", f"Expected WARN for {label_noend}, got {res_ne}")
            self.assertIn("1 non-success/warning span(s)", res_ne.summary)
            self.assertFalse(any("OpenCode note:" in d for d in res_ne.details))

        #    (c) Unparseable corrupt lines (truncated, brace-wrapped, brace-wrapped Success fast-path bypass,
        #        and brace-wrapped otlp-span bypass) MUST fail closed -> WARN.
        for bad_corrupt_line, expect_rescan_opens in (
            ('{"type":"effect-span","truncated":', 1),
            ('{"type":"effect-span","traceId":BROKEN}', 1),
            (
                '{"type":"effect-span","traceId":BROKEN,"exit":{"_tag":"Success"},"endTimeUnixNano":"'
                + str(self._ns(701.0))
                + '"}',
                2,
            ),
            ('{"type":"otlp-span","traceId":BROKEN}', 2),
        ):
            self._write_trace(
                "server.trace.ndjson",
                [
                    _make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id="t-corrupt-fc", span_id="c1", parent_span_id="p1", end_ns=self._ns(700.0), duration_ms=1000.0, attributes=valid_attrs),
                    bad_corrupt_line,
                    _make_span("OpenCodeServerOwner.withServer", tag="Success", trace_id="t-corrupt-fc", span_id="p1", end_ns=self._ns(702.0), duration_ms=5000.0),
                ],
            )
            with mock.patch.object(
                t3v, "_open_trace_files_for_session", wraps=t3v._open_trace_files_for_session
            ) as open_spy_c:
                res_corrupt = _run_with_env(applied_patches=None, runtime_env={})
            srv_opens = [c for c in open_spy_c.call_args_list if c.args and c.args[0] == "server.trace.ndjson"]
            self.assertEqual(len(srv_opens), expect_rescan_opens, f"Unexpected opens for {bad_corrupt_line!r}: {srv_opens}")
            self.assertEqual(res_corrupt.status, "WARN", f"Expected fail-closed WARN for {bad_corrupt_line!r}, got {res_corrupt}")
            self.assertIn("1 non-success/warning span(s)", res_corrupt.summary, f"Unexpected: {res_corrupt}")
            self.assertFalse(any("OpenCode note:" in d for d in res_corrupt.details))

        #    (d) Pre-session corrupt line cleared by valid pre-session span (end_ns < cutoff_ns) before
        #        any in-session span MUST NOT poison suppression (PASS + hygiene note); trailing
        #        unterminated in-session EOF line MUST STILL fail closed (WARN).
        self._write_trace(
            "server.trace.ndjson",
            [
                '{"truncated_previous_session":',
                _make_span("PrevSession.shutdown", tag="Success", trace_id="t-old", span_id="old1", end_ns=self._ns(-10.0), duration_ms=50.0),
                _make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id="t-presess-ok", span_id="c1", parent_span_id="p1", end_ns=self._ns(710.0), duration_ms=1000.0, attributes=valid_attrs),
                _make_span("OpenCodeServerOwner.withServer", tag="Success", trace_id="t-presess-ok", span_id="p1", end_ns=self._ns(712.0), duration_ms=5000.0),
            ],
        )
        with mock.patch.object(
            t3v, "_open_trace_files_for_session", wraps=t3v._open_trace_files_for_session
        ) as open_spy_pre:
            res_presess = _run_with_env(applied_patches=None, runtime_env={})
        self.assertEqual(
            len([c for c in open_spy_pre.call_args_list if c.args and c.args[0] == "server.trace.ndjson"]),
            2,
        )
        self.assertEqual(res_presess.status, "PASS", f"Pre-session torn line should not block suppression: {res_presess}")
        self.assertTrue(any("OpenCode note: 1 GET /api/model/default" in d for d in res_presess.details))
        self.assertTrue(any("Trace hygiene note (server.trace.ndjson): skipped 1 corrupt" in d for d in res_presess.details))

        # Trailing unterminated in-session EOF line -> MUST fail closed!
        self._write_trace(
            "server.trace.ndjson",
            [
                _make_span("PrevSession.shutdown", tag="Success", trace_id="t-old", span_id="old1", end_ns=self._ns(-10.0), duration_ms=50.0),
                _make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id="t-eof-corrupt", span_id="c1", parent_span_id="p1", end_ns=self._ns(710.0), duration_ms=1000.0, attributes=valid_attrs),
                _make_span("OpenCodeServerOwner.withServer", tag="Success", trace_id="t-eof-corrupt", span_id="p1", end_ns=self._ns(712.0), duration_ms=5000.0),
                '{"type":"effect-span","partial_eof":',
            ],
        )
        res_eof = _run_with_env(applied_patches=None, runtime_env={})
        self.assertEqual(res_eof.status, "WARN", f"Trailing in-session corrupt line must fail closed: {res_eof}")
        self.assertFalse(any("OpenCode note:" in d for d in res_eof.details))

        #    (e) Rescan-only failure modes: pre-cutoff parent (dend < cutoff_ns), rescan OSError on open,
        #        rescan OSError on read, and corrupt line appearing only during rescan -> ALL fail closed!
        self._write_trace(
            "server.trace.ndjson",
            [
                _make_span("OpenCodeServerOwner.withServer", tag="Success", trace_id="t-prec-parent", span_id="p1", end_ns=self._ns(-0.01), duration_ms=5000.0),
                _make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id="t-prec-parent", span_id="c1", parent_span_id="p1", end_ns=self._ns(0.02), duration_ms=1000.0, attributes=valid_attrs),
            ],
        )
        res_pre_parent = _run_with_env(applied_patches=None, runtime_env={})
        self.assertEqual(res_pre_parent.status, "WARN", f"Pre-cutoff parent must not suppress: {res_pre_parent}")
        self.assertFalse(any("OpenCode note:" in d for d in res_pre_parent.details))

        clean_pair = [
            _make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id="t-rescan-err", span_id="c1", parent_span_id="p1", end_ns=self._ns(720.0), duration_ms=1000.0, attributes=valid_attrs),
            _make_span("OpenCodeServerOwner.withServer", tag="Success", trace_id="t-rescan-err", span_id="p1", end_ns=self._ns(722.0), duration_ms=5000.0),
        ]
        self._write_trace("server.trace.ndjson", clean_pair)
        orig_open = t3v._open_trace_files_for_session

        # Rescan OSError on open
        open_calls_1 = {"n": 0}
        @contextlib.contextmanager
        def _fail_second_open(log_name: str, started_at: datetime) -> Iterator[list[tuple[Path, Any]]]:
            if log_name == "server.trace.ndjson":
                open_calls_1["n"] += 1
                if open_calls_1["n"] == 2:
                    raise OSError("rescan open EIO")
            with orig_open(log_name, started_at) as files:
                yield files

        with mock.patch.object(t3v, "_open_trace_files_for_session", side_effect=_fail_second_open):
            res_open_err = _run_with_env(applied_patches=None, runtime_env={})
        self.assertEqual(open_calls_1["n"], 2)
        self.assertEqual(res_open_err.status, "WARN", f"Rescan open OSError must fail closed: {res_open_err}")
        self.assertFalse(any("OpenCode note:" in d for d in res_open_err.details))

        # Rescan OSError on read (NON-VACUOUS: yield valid child + Success parent from rotated .1
        # first so oc_dm_verified_parents & oc_dm_key_counts are fully populated, then raise OSError
        # reading the active file so oc_dm_rescan_ok = False is genuinely exercised!).
        open_calls_2 = {"n": 0}
        class _BoomFile:
            def __iter__(self) -> Iterator[str]:
                raise OSError("rescan read EIO")

        self._write_trace("server.trace.ndjson.1", clean_pair, mtime_offset_s=721.0)
        self._write_trace(
            "server.trace.ndjson",
            [_make_span("health.ping", tag="Success", trace_id="t-noop", span_id="h1", end_ns=self._ns(725.0))],
            mtime_offset_s=726.0,
        )

        @contextlib.contextmanager
        def _fail_second_read(log_name: str, started_at: datetime) -> Iterator[list[tuple[Path, Any]]]:
            if log_name == "server.trace.ndjson":
                open_calls_2["n"] += 1
                if open_calls_2["n"] == 2:
                    rot_path = self.logs_dir / "server.trace.ndjson.1"
                    with rot_path.open("r", encoding="utf-8") as rot_fh:
                        yield [
                            (rot_path, rot_fh),
                            (self.logs_dir / "server.trace.ndjson", _BoomFile()),
                        ]
                    return
            with orig_open(log_name, started_at) as files:
                yield files

        with mock.patch.object(t3v, "_open_trace_files_for_session", side_effect=_fail_second_read):
            res_read_err = _run_with_env(applied_patches=None, runtime_env={})
        self.assertEqual(open_calls_2["n"], 2)
        self.assertEqual(res_read_err.status, "WARN", f"Rescan read OSError must fail closed: {res_read_err}")
        self.assertFalse(any("OpenCode note:" in d for d in res_read_err.details))
        (self.logs_dir / "server.trace.ndjson.1").unlink()

        # Cross-file EOF latch & out-of-order in-session corrupt-Success before pre-session span -> WARN!
        # (a) Torn line at EOF of rotated .1 followed by pre-session span (T-5s) in active file MUST NOT reset!
        self._write_trace("server.trace.ndjson.1", ['{"torn_in_rotated_1":'], mtime_offset_s=5.0)
        self._write_trace(
            "server.trace.ndjson",
            [
                _make_span("PrevSession.op", tag="Success", trace_id="t-old-x", span_id="old1", end_ns=self._ns(-5.0)),
                *clean_pair,
            ],
            mtime_offset_s=725.0,
        )
        res_xfile_torn = _run_with_env(applied_patches=None, runtime_env={})
        self.assertEqual(res_xfile_torn.status, "WARN", f"Torn EOF in rotated .1 must latch across files: {res_xfile_torn}")
        self.assertFalse(any("OpenCode note:" in d for d in res_xfile_torn.details))
        (self.logs_dir / "server.trace.ndjson.1").unlink()

        # (b) Out-of-order corrupt-Success(T+5s), unicode-escaped timestamp key, scientific timestamp,
        #     and torn mid-timestamp before pre-session span(T-5s) MUST ALL latch & fail closed!
        for ooo_label, ooo_line in (
            ("corrupt-success", '{"type":"effect-span","traceId":BROKEN,"exit":{"_tag":"Success"},"endTimeUnixNano":"' + str(self._ns(5.0)) + '"}'),
            ("escaped-key", '{"type":"effect-span","traceId":BROKEN,"\\u0065ndTimeUnixNano":"' + str(self._ns(5.0)) + '"}'),
            ("sci-ts", '{"type":"effect-span","traceId":BROKEN,"endTimeUnixNano":1.85e18}'),
            ("torn-ts", '{"type":"effect-span","traceId":BROKEN,"endTimeUnixNano":"17979'),
        ):
            self._write_trace(
                "server.trace.ndjson",
                [
                    ooo_line,
                    _make_span("PrevSession.op", tag="Success", trace_id="t-old-ooo", span_id="old1", end_ns=self._ns(-5.0)),
                    *clean_pair,
                ],
            )
            res_ooo_corrupt = _run_with_env(applied_patches=None, runtime_env={})
            self.assertEqual(res_ooo_corrupt.status, "WARN", f"Out-of-order {ooo_label} before pre(T-5s) must fail closed: {res_ooo_corrupt}")
            self.assertFalse(any("OpenCode note:" in d for d in res_ooo_corrupt.details))

        # (c) <torn>\x00\x00{valid} NUL salvage discards truncated record bytes -> MUST fail oc_dm rescan closed;
        #     plain leading \x00\x00{valid} padding (no discarded non-NUL garbage) MUST still PASS!
        self._write_trace(
            "server.trace.ndjson",
            [
                '{"type":"effect-span","traceId":"t-rescan-err","spanId":"p1","truncated\x00\x00'
                + _make_span("Health.ok", tag="Success", trace_id="t-ok-sal", span_id="ok1", end_ns=self._ns(719.0)),
                *clean_pair,
            ],
        )
        res_nul_garb = _run_with_env(applied_patches=None, runtime_env={})
        self.assertEqual(res_nul_garb.status, "WARN", f"<torn>\\0\\0{{valid}} must fail oc_dm closed: {res_nul_garb}")
        self.assertFalse(any("OpenCode note:" in d for d in res_nul_garb.details))

        self._write_trace(
            "server.trace.ndjson",
            [
                ("\x00" * 16) + _make_span("Health.ok", tag="Success", trace_id="t-ok-nul", span_id="ok1", end_ns=self._ns(719.0)),
                *clean_pair,
            ],
        )
        res_nul_clean = _run_with_env(applied_patches=None, runtime_env={})
        self.assertEqual(res_nul_clean.status, "PASS", f"Plain leading NUL padding should still PASS: {res_nul_clean}")
        self.assertTrue(any("OpenCode note: 1 GET /api/model/default" in d for d in res_nul_clean.details))

        # (d) Dead parent name "OpenCodeRuntime.loadOpenCode2Catalog" MUST NOT suppress -> WARN.
        self._write_trace(
            "server.trace.ndjson",
            [
                _make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id="t-dead-p", span_id="c1", parent_span_id="p1", end_ns=self._ns(730.0), duration_ms=1000.0, attributes=valid_attrs),
                _make_span("OpenCodeRuntime.loadOpenCode2Catalog", tag="Success", trace_id="t-dead-p", span_id="p1", end_ns=self._ns(732.0), duration_ms=5000.0),
            ],
        )
        res_dead_p = _run_with_env(applied_patches=None, runtime_env={})
        self.assertEqual(res_dead_p.status, "WARN", f"Dead parent name must not suppress: {res_dead_p}")
        self.assertFalse(any("OpenCode note:" in d for d in res_dead_p.details))

        # (e) Rotated-away startup coverage note fires when >=2 rotated files exist with no pre-cutoff span
        #     and earliest retained span > started_at + 60s.
        self._write_trace(
            "server.trace.ndjson.2",
            [_make_span("Health.ping", tag="Success", trace_id="t-r2", span_id="r2", end_ns=self._ns(600.0))],
            mtime_offset_s=605.0,
        )
        self._write_trace(
            "server.trace.ndjson.1",
            [_make_span("Health.ping", tag="Success", trace_id="t-r1", span_id="r1", end_ns=self._ns(900.0))],
            mtime_offset_s=905.0,
        )
        self._write_trace(
            "server.trace.ndjson",
            [_make_span("Health.ping", tag="Success", trace_id="t-r0", span_id="r0", end_ns=self._ns(1200.0))],
            mtime_offset_s=1205.0,
        )
        res_cov = _run_with_env(applied_patches=None, runtime_env={})
        self.assertEqual(res_cov.status, "PASS")
        self.assertTrue(
            any("Coverage note (server.trace.ndjson): earliest retained span ended ~10m after server startup" in d for d in res_cov.details),
            f"Missing coverage note: {res_cov.details}",
        )
        (self.logs_dir / "server.trace.ndjson.2").unlink()
        (self.logs_dir / "server.trace.ndjson.1").unlink()

        # Corrupt line appearing only on rescan (mid-scan append)
        open_calls_3 = {"n": 0}
        @contextlib.contextmanager
        def _corrupt_on_rescan(log_name: str, started_at: datetime) -> Iterator[list[tuple[Path, Any]]]:
            if log_name == "server.trace.ndjson":
                open_calls_3["n"] += 1
                if open_calls_3["n"] == 2:
                    with (self.logs_dir / "server.trace.ndjson").open("a", encoding="utf-8") as afh:
                        afh.write('{"mid_scan_corrupt":\n')
            with orig_open(log_name, started_at) as files:
                yield files

        self._write_trace("server.trace.ndjson", clean_pair)
        with mock.patch.object(t3v, "_open_trace_files_for_session", side_effect=_corrupt_on_rescan):
            res_mid_corrupt = _run_with_env(applied_patches=None, runtime_env={})
        self.assertEqual(open_calls_3["n"], 2)
        self.assertEqual(res_mid_corrupt.status, "WARN", f"Corrupt line on rescan must fail closed: {res_mid_corrupt}")
        self.assertFalse(any("OpenCode note:" in d for d in res_mid_corrupt.details))

        # 9. Custom OpenCode providerInstanceId per-instance timeout bounds & wrong-driver/absent-attr fail-closed:
        #    default "opencode" has 60000ms (-> 10s), custom "lab" has 5000ms (-> 1s),
        #    and "wrong-driver" (driver="codex") with 60000ms MUST fail closed even under server env 60000!
        ud_dir = self.tmp_root / "userdata"
        ud_dir.mkdir(parents=True, exist_ok=True)
        (ud_dir / "settings.json").write_text(
            json.dumps({
                "providerInstances": {
                    " opencode ": {
                        "driver": "opencode",
                        "environment": [{"name": "T3CODE_OPENCODE_PROBE_TIMEOUT_MS", "value": "60000"}],
                    },
                    "lab": {
                        "driver": "opencode",
                        "environment": [{"name": "T3CODE_OPENCODE_PROBE_TIMEOUT_MS", "value": "5000"}],
                    },
                    "wrong-driver": {
                        "driver": "codex",
                        "environment": [{"name": "T3CODE_OPENCODE_PROBE_TIMEOUT_MS", "value": "60000"}],
                    },
                }
            }),
            encoding="utf-8",
        )
        # (a) Mixed session: explicit default opencode 10s + lab 1s + trimmed " lab " 1s -> ALL 3 PASS!
        self._write_trace(
            "server.trace.ndjson",
            [
                _make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id="t-inst-oc", span_id="c1", parent_span_id="p1", end_ns=self._ns(300.0), duration_ms=10000.3, attributes=valid_attrs),
                _make_span("OpenCodeServerOwner.withServer", tag="Success", trace_id="t-inst-oc", span_id="p1", end_ns=self._ns(305.0), duration_ms=20000.0),
                _make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id="t-inst-lab1", span_id="c1", parent_span_id="p1", end_ns=self._ns(320.0), duration_ms=1000.4, attributes={**valid_attrs, "providerInstanceId": "lab"}),
                _make_span("OpenCodeServerOwner.withServer", tag="Success", trace_id="t-inst-lab1", span_id="p1", end_ns=self._ns(322.0), duration_ms=5000.0),
                _make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id="t-inst-lab2", span_id="c1", parent_span_id="p1", end_ns=self._ns(330.0), duration_ms=1000.4, attributes={**valid_attrs, "providerInstanceId": "\ufeff lab \ufeff"}),
                _make_span("OpenCodeServerOwner.withServer", tag="Success", trace_id="t-inst-lab2", span_id="p1", end_ns=self._ns(332.0), duration_ms=5000.0),
            ],
        )
        res_inst_ok = _run_with_env(
            applied_patches={"local-opencode-cold-start"},
            runtime_env={"T3CODE_OPENCODE_PROBE_TIMEOUT_MS": "60000"},
        )
        self.assertEqual(res_inst_ok.status, "PASS", f"Expected PASS for mixed instance bounds, got {res_inst_ok}")
        self.assertTrue(
            any("OpenCode note: 3 GET /api/model/default timeout span(s)" in d for d in res_inst_ok.details),
            f"Missing OpenCode note: {res_inst_ok.details}",
        )

        # (b) Under server env 60000: configured "custom-oc" & "True" (driver="opencode") suppress without
        #     poisoning cache key for subsequent non-string True / 123, while "lab" (5000ms -> 1s) with 10s,
        #     "wrong-driver" (driver="codex"), ALL built-in non-opencode drivers ("codex", "cursor", "fx",
        #     "kiro", "muse", "acpRegistry"), unconfigured slugs, non-slugs ("\x00bad", "bad id", "a"*65),
        #     blank, and non-str (True, 123) MUST ALL fail closed!
        (ud_dir / "settings.json").write_text(
            json.dumps({
                "providerInstances": {
                    " opencode ": {
                        "driver": "opencode",
                        "environment": [{"name": "T3CODE_OPENCODE_PROBE_TIMEOUT_MS", "value": "60000"}],
                    },
                    "lab": {
                        "driver": "opencode",
                        "environment": [{"name": "T3CODE_OPENCODE_PROBE_TIMEOUT_MS", "value": "5000"}],
                    },
                    "custom-oc": {"driver": "opencode"},
                    "True": {"driver": "opencode"},
                    "wrong-driver": {
                        "driver": "codex",
                        "environment": [{"name": "T3CODE_OPENCODE_PROBE_TIMEOUT_MS", "value": "60000"}],
                    },
                }
            }),
            encoding="utf-8",
        )
        bad_inst_ids: list[tuple[str, Any, float]] = [
            ("lab-10s", "lab", 10000.3),
            ("wrongdrv10", "wrong-driver", 10000.3),
            ("wrongdrv1", "wrong-driver", 1000.3),
            ("blank", "   ", 10000.3),
            ("nulstr", "\x00bad", 10000.3),
            ("badid", "bad id", 10000.3),
            ("longid", "a" * 65, 10000.3),
            ("codex", "codex", 10000.3),
            ("cursor", "cursor", 10000.3),
            ("fx", "fx", 10000.3),
            ("kiro", "kiro", 10000.3),
            ("muse", "muse", 10000.3),
            ("acpreg", "acpRegistry", 10000.3),
            ("unconf", "unconfigured-slug", 10000.3),
            ("booltrue", True, 10000.3),
            ("nonst", 123, 10000.3),
        ]
        inst_bad_lines: list[str] = [
            # Configured valid slugs "custom-oc" & "True" suppress (proving "True" str does NOT collide with bool True!)
            _make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id="t-inst-validslug", span_id="c1", parent_span_id="p1", end_ns=self._ns(401.0), duration_ms=10000.3, attributes={**valid_attrs, "providerInstanceId": "custom-oc"}),
            _make_span("OpenCodeServerOwner.withServer", tag="Success", trace_id="t-inst-validslug", span_id="p1", end_ns=self._ns(402.0), duration_ms=20000.0),
            _make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id="t-inst-truestr", span_id="c1", parent_span_id="p1", end_ns=self._ns(403.0), duration_ms=10000.3, attributes={**valid_attrs, "providerInstanceId": "True"}),
            _make_span("OpenCodeServerOwner.withServer", tag="Success", trace_id="t-inst-truestr", span_id="p1", end_ns=self._ns(404.0), duration_ms=20000.0),
        ]
        for idx, (tag_id, bad_pid, dur_ms) in enumerate(bad_inst_ids):
            t_off = 410.0 + idx * 3.0
            inst_bad_lines.append(
                _make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id=f"t-inst-{tag_id}", span_id="c1", parent_span_id="p1", end_ns=self._ns(t_off), duration_ms=dur_ms, attributes={**valid_attrs, "providerInstanceId": bad_pid})
            )
            inst_bad_lines.append(
                _make_span("OpenCodeServerOwner.withServer", tag="Success", trace_id=f"t-inst-{tag_id}", span_id="p1", end_ns=self._ns(t_off + 1.0), duration_ms=20000.0)
            )
        self._write_trace("server.trace.ndjson", inst_bad_lines)
        res_inst_bad = _run_with_env(
            applied_patches={"local-opencode-cold-start"},
            runtime_env={"T3CODE_OPENCODE_PROBE_TIMEOUT_MS": "60000"},
        )
        self.assertEqual(res_inst_bad.status, "WARN")
        self.assertIn(f"{len(bad_inst_ids)} non-success/warning span(s)", res_inst_bad.summary, f"Unexpected: {res_inst_bad}")
        self.assertTrue(any("OpenCode note: 2 GET /api/model/default" in d for d in res_inst_bad.details))

        # Under rejected settings.json (upstream falls back to defaults where only "opencode" exists):
        # explicit "wrong-driver" MUST fail closed (WARN), while explicit "opencode" still suppresses!
        (ud_dir / "settings.json").write_text(json.dumps({"enableDeviceSupport": "invalid-bool"}), encoding="utf-8")
        self._write_trace(
            "server.trace.ndjson",
            [
                _make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id="t-rej-wd", span_id="c1", parent_span_id="p1", end_ns=self._ns(480.0), duration_ms=10000.3, attributes={**valid_attrs, "providerInstanceId": "wrong-driver"}),
                _make_span("OpenCodeServerOwner.withServer", tag="Success", trace_id="t-rej-wd", span_id="p1", end_ns=self._ns(485.0), duration_ms=20000.0),
                _make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id="t-rej-oc", span_id="c1", parent_span_id="p1", end_ns=self._ns(486.0), duration_ms=10000.3, attributes={**valid_attrs, "providerInstanceId": "opencode"}),
                _make_span("OpenCodeServerOwner.withServer", tag="Success", trace_id="t-rej-oc", span_id="p1", end_ns=self._ns(488.0), duration_ms=20000.0),
            ],
        )
        res_rej_inst = _run_with_env(
            applied_patches={"local-opencode-cold-start"},
            runtime_env={"T3CODE_OPENCODE_PROBE_TIMEOUT_MS": "60000"},
        )
        self.assertEqual(res_rej_inst.status, "WARN", f"wrong-driver under rejected settings must fail closed: {res_rej_inst}")
        self.assertIn("1 non-success/warning span(s)", res_rej_inst.summary)
        self.assertTrue(any("OpenCode note: 1 GET /api/model/default" in d for d in res_rej_inst.details))

        # Restore multi-instance settings for (c) below.
        (ud_dir / "settings.json").write_text(
            json.dumps({
                "providerInstances": {
                    " opencode ": {
                        "driver": "opencode",
                        "environment": [{"name": "T3CODE_OPENCODE_PROBE_TIMEOUT_MS", "value": "60000"}],
                    },
                    "lab": {
                        "driver": "opencode",
                        "environment": [{"name": "T3CODE_OPENCODE_PROBE_TIMEOUT_MS", "value": "5000"}],
                    },
                    "wrong-driver": {
                        "driver": "codex",
                        "environment": [{"name": "T3CODE_OPENCODE_PROBE_TIMEOUT_MS", "value": "60000"}],
                    },
                }
            }),
            encoding="utf-8",
        )

        # (c) Absent providerInstanceId (as emitted by followMachineCatalog / refreshWorkspaceSnapshot):
        #     divergent opencode instances ("opencode"=60000 vs "lab"=5000) -> FAIL CLOSED (WARN);
        #     omitted default "opencode" (inherits 60000) + "lab"=5000 -> FAIL CLOSED (WARN);
        #     zero opencode instances ("opencode" rebound to "codex") -> FAIL CLOSED (WARN);
        #     single opencode instance OR agreeing opencode instances -> PASS!
        # Include BOTH 10000.3ms (matches opencode) and 1000.3ms (matches lab) spans so neither can silently pass!
        no_inst_attrs = {k: v for k, v in valid_attrs.items() if k != "providerInstanceId"}
        self._write_trace(
            "server.trace.ndjson",
            [
                _make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id="t-absent-inst-10s", span_id="c1", parent_span_id="p1", end_ns=self._ns(490.0), duration_ms=10000.3, attributes=no_inst_attrs),
                _make_span("OpenCodeServerOwner.withServer", tag="Success", trace_id="t-absent-inst-10s", span_id="p1", end_ns=self._ns(495.0), duration_ms=20000.0),
                _make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id="t-absent-inst-1s", span_id="c1", parent_span_id="p1", end_ns=self._ns(500.0), duration_ms=1000.3, attributes=no_inst_attrs),
                _make_span("OpenCodeServerOwner.withServer", tag="Success", trace_id="t-absent-inst-1s", span_id="p1", end_ns=self._ns(502.0), duration_ms=5000.0),
            ],
        )
        # Divergent (opencode=60000, lab=5000) -> BOTH WARN!
        res_div = _run_with_env(
            applied_patches={"local-opencode-cold-start"},
            runtime_env={"T3CODE_OPENCODE_PROBE_TIMEOUT_MS": "60000"},
        )
        self.assertEqual(res_div.status, "WARN", f"Divergent opencode instances must fail closed: {res_div}")
        self.assertIn("2 non-success/warning span(s)", res_div.summary)

        # Omitted default "opencode" (inherits server env 60000) + "lab"=5000 -> BOTH WARN!
        (ud_dir / "settings.json").write_text(
            json.dumps({
                "providerInstances": {
                    "lab": {
                        "driver": "opencode",
                        "environment": [{"name": "T3CODE_OPENCODE_PROBE_TIMEOUT_MS", "value": "5000"}],
                    }
                }
            }),
            encoding="utf-8",
        )
        res_div_implicit = _run_with_env(
            applied_patches={"local-opencode-cold-start"},
            runtime_env={"T3CODE_OPENCODE_PROBE_TIMEOUT_MS": "60000"},
        )
        self.assertEqual(res_div_implicit.status, "WARN", f"Implicit default + divergent lab must fail closed: {res_div_implicit}")
        self.assertIn("2 non-success/warning span(s)", res_div_implicit.summary)

        # Zero opencode instances ("opencode" rebound to codex) -> BOTH WARN!
        (ud_dir / "settings.json").write_text(
            json.dumps({
                "providerInstances": {
                    "opencode": {"driver": "codex", "environment": []}
                }
            }),
            encoding="utf-8",
        )
        res_zero_oc = _run_with_env(
            applied_patches={"local-opencode-cold-start"},
            runtime_env={"T3CODE_OPENCODE_PROBE_TIMEOUT_MS": "60000"},
        )
        self.assertEqual(res_zero_oc.status, "WARN", f"Zero opencode instances must fail closed: {res_zero_oc}")
        self.assertIn("2 non-success/warning span(s)", res_zero_oc.summary)

        # Switch back to single 10s absent-attr span for agreeing/single PASS tests
        self._write_trace(
            "server.trace.ndjson",
            [
                _make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id="t-absent-inst", span_id="c1", parent_span_id="p1", end_ns=self._ns(490.0), duration_ms=10000.3, attributes=no_inst_attrs),
                _make_span("OpenCodeServerOwner.withServer", tag="Success", trace_id="t-absent-inst", span_id="p1", end_ns=self._ns(495.0), duration_ms=20000.0),
            ],
        )

        # Single opencode instance -> PASS
        (ud_dir / "settings.json").write_text(
            json.dumps({
                "providerInstances": {
                    "opencode": {
                        "driver": "opencode",
                        "environment": [{"name": "T3CODE_OPENCODE_PROBE_TIMEOUT_MS", "value": "60000"}],
                    }
                }
            }),
            encoding="utf-8",
        )
        res_single_oc = _run_with_env(
            applied_patches={"local-opencode-cold-start"},
            runtime_env={},
        )
        self.assertEqual(res_single_oc.status, "PASS", f"Single opencode instance must suppress absent-attr span: {res_single_oc}")

        # Multiple agreeing opencode instances (both resolve to 10s) -> PASS
        (ud_dir / "settings.json").write_text(
            json.dumps({
                "providerInstances": {
                    "opencode": {
                        "driver": "opencode",
                        "environment": [{"name": "T3CODE_OPENCODE_PROBE_TIMEOUT_MS", "value": "60000"}],
                    },
                    "lab": {
                        "driver": "opencode",
                        "environment": [{"name": "T3CODE_OPENCODE_PROBE_TIMEOUT_MS", "value": "30000"}],
                    },
                }
            }),
            encoding="utf-8",
        )
        res_agree_oc = _run_with_env(
            applied_patches={"local-opencode-cold-start"},
            runtime_env={},
        )
        self.assertEqual(res_agree_oc.status, "PASS", f"Agreeing opencode instances (both -> 10s) must suppress: {res_agree_oc}")

    def test_cold_start_github_credentials_from_active_timeout_recovery_and_fail_closed(self) -> None:
        get_to = "VcsProcessTimeoutError: VCS process timed out in GitHubCredentials.get: gh (/home/frontstreet) after 10000ms"
        gh_msg = "GitHubCliTimeoutError: The GitHub CLI did not hand over a credential for github.com within 10 seconds."

        # 1. Positive (#51986 stack): VcsProcess.run -> GitHubCredentials.fromActive -> lookup -> get -> caller cascade
        #    with later clean GitHubCredentials.get Success -> PASS + recovered note.
        self._write_trace(
            "server.trace.ndjson",
            [
                _make_span("VcsProcess.run", tag="Failure", cause=get_to, trace_id="tid-fa-ok", span_id="v1", parent_span_id="fa1", end_ns=self._ns(20.0)),
                _make_span("GitHubCredentials.fromActive", tag="Failure", cause=gh_msg, trace_id="tid-fa-ok", span_id="fa1", parent_span_id="lk1", end_ns=self._ns(20.05)),
                _make_span("GitHubCredentials.lookup", tag="Failure", cause=gh_msg, trace_id="tid-fa-ok", span_id="lk1", parent_span_id="get1", end_ns=self._ns(20.1)),
                _make_span("GitHubCredentials.get", tag="Failure", cause=gh_msg, trace_id="tid-fa-ok", span_id="get1", parent_span_id="pr1", end_ns=self._ns(20.15)),
                _make_span("PullRequestService.withRoutingCredential", tag="Failure", cause="GitHubFailure:", trace_id="tid-fa-ok", span_id="pr1", parent_span_id=None, end_ns=self._ns(20.2)),
                _make_span("GitHubCredentials.get", tag="Success", trace_id="tid-fa-rec", span_id="ok1", end_ns=self._ns(90.0)),
            ],
        )
        res_ok = self._run_check_traces()
        self.assertEqual(res_ok.status, "PASS", f"Expected PASS, got {res_ok}")
        self.assertTrue(
            any("5 GitHubCredentials.get timeout span(s) subsequently recovered" in d for d in res_ok.details),
            f"Unexpected details: {res_ok.details}",
        )

        # 2. Negative: Unrecovered fromActive timeout + same-trace GitHubCredentials.get Success
        #    MUST be tainted by _is_github_creds_failure -> WARN.
        self._write_trace(
            "server.trace.ndjson",
            [
                _make_span("GitHubCredentials.fromActive", tag="Failure", cause=gh_msg, trace_id="tid-fa-norec", span_id="fa-nr", end_ns=self._ns(20.0)),
                _make_span("GitHubCredentials.get", tag="Success", trace_id="tid-fa-norec", span_id="same-ok", end_ns=self._ns(25.0)),
            ],
        )
        res_norec = self._run_check_traces()
        self.assertEqual(res_norec.status, "WARN")
        self.assertIn("1 non-success/warning span(s)", res_norec.summary, f"Unexpected: {res_norec}")
        self.assertFalse(any("subsequently recovered" in d for d in res_norec.details))

        # 3. Negative: Post-cold-start fromActive timeout (even with later recovery) -> WARN.
        self._write_trace(
            "server.trace.ndjson",
            [
                _make_span("GitHubCredentials.fromActive", tag="Failure", cause=gh_msg, trace_id="tid-fa-late", span_id="fa-late", end_ns=self._ns(120.0)),
                _make_span("GitHubCredentials.get", tag="Success", trace_id="tid-fa-late-rec", span_id="ok-late", end_ns=self._ns(200.0)),
            ],
        )
        res_late = self._run_check_traces(max_probe_s=60.0)
        self.assertEqual(res_late.status, "WARN")
        self.assertIn("1 non-success/warning span(s)", res_late.summary, f"Unexpected: {res_late}")

        # 4. Negative: Non-timeout fromActive failure (GitHubNotSignedInError / bare GitHubFailure)
        #    even with child VcsProcess.run timeout and later clean recovery -> MUST NOT suppress fromActive or ancestors!
        self._write_trace(
            "server.trace.ndjson",
            [
                _make_span("VcsProcess.run", tag="Failure", cause=get_to, trace_id="tid-fa-nsi", span_id="v-nsi", parent_span_id="fa-nsi", end_ns=self._ns(20.0)),
                _make_span("GitHubCredentials.fromActive", tag="Failure", cause="GitHubNotSignedInError: not signed in", trace_id="tid-fa-nsi", span_id="fa-nsi", parent_span_id="lk-nsi", end_ns=self._ns(20.1)),
                _make_span("GitHubCredentials.lookup", tag="Failure", cause="GitHubNotSignedInError: not signed in", trace_id="tid-fa-nsi", span_id="lk-nsi", parent_span_id=None, end_ns=self._ns(20.2)),
                _make_span("GitHubCredentials.fromActive", tag="Failure", cause="GitHubFailure:", trace_id="tid-fa-bare", span_id="fa-bare", end_ns=self._ns(21.0)),
                _make_span("GitHubCredentials.get", tag="Success", trace_id="tid-fa-rec2", span_id="ok2", end_ns=self._ns(90.0)),
            ],
        )
        res_neg = self._run_check_traces()
        self.assertEqual(res_neg.status, "WARN")
        # Only VcsProcess.run timeout is suppressed; fromActive (NotSignedIn), lookup (NotSignedIn), fromActive (bare) all WARN.
        self.assertIn("3 non-success/warning span(s)", res_neg.summary, f"Unexpected: {res_neg}")
        joined = "\n".join(res_neg.details)
        self.assertIn("Failure GitHubCredentials.fromActive", joined)
        self.assertIn("Failure GitHubCredentials.lookup", joined)

    def test_cold_start_auth_session_499_interrupt_tree_recovery_and_fail_closed(self) -> None:
        clean_cause = "InterruptError: All fibers interrupted without error\n    at sqlite"
        valid_attrs = {
            "http.request.method": "GET",
            "url.path": "/api/auth/session",
            "http.route": "/api/auth/session",
            "http.response.status_code": 499,
        }

        def _auth_tree(
            tid: str,
            offset_s: float,
            *,
            attrs: dict[str, Any] | None = None,
            root_cause: str = clean_cause,
            child_cause: str = clean_cause,
            extra_spans: list[str] | None = None,
        ) -> list[str]:
            spans = [
                _make_span("sqlite", tag="Interrupted", cause=child_cause, trace_id=tid, span_id="s-sql", parent_span_id="s-ver", end_ns=self._ns(offset_s)),
                _make_span("SessionStore.verify", tag="Interrupted", cause=child_cause, trace_id=tid, span_id="s-ver", parent_span_id="s-get", end_ns=self._ns(offset_s + 0.001)),
                _make_span("EnvironmentAuth.getSessionState", tag="Interrupted", cause=child_cause, trace_id=tid, span_id="s-get", parent_span_id="s-sess", end_ns=self._ns(offset_s + 0.002)),
                _make_span("environment.auth.session", tag="Interrupted", cause=child_cause, trace_id=tid, span_id="s-sess", parent_span_id="s-http", end_ns=self._ns(offset_s + 0.003)),
                # Non-empty parentSpanId propagated from renderer OTLP traceparent (live observed pattern).
                _make_span("GET", tag="Interrupted", cause=root_cause, trace_id=tid, span_id="s-http", parent_span_id="db1923bf2567dcf8", end_ns=self._ns(offset_s + 0.004), attributes=valid_attrs if attrs is None else attrs),
            ]
            if extra_spans:
                spans.extend(extra_spans)
            return spans

        # 1. Positive (across rotated .1 + active server.trace.ndjson): exact 5-span cold-start 499 tree
        #    with non-empty renderer parentSpanId + same-trace post-abort clean environment.auth.session Success
        #    on a sibling HTTP attempt (fetchEnvironmentSessionState retry shares traceId) -> PASS + note.
        tree_lines = _auth_tree("tid-auth-ok", 30.25)
        self._write_trace("server.trace.ndjson.1", tree_lines[:3], mtime_offset_s=31.0)
        self._write_trace(
            "server.trace.ndjson",
            [
                *tree_lines[3:],
                _make_span(
                    "environment.auth.session",
                    tag="Success",
                    trace_id="tid-auth-ok",
                    span_id="ok-sess",
                    parent_span_id="s-http-retry-2",
                    end_ns=self._ns(30.93),
                    duration_ms=675.0,
                ),
            ],
            mtime_offset_s=35.0,
        )
        res_ok = self._run_check_traces(max_probe_s=60.0)
        self.assertEqual(res_ok.status, "PASS", f"Expected PASS, got {res_ok}")
        self.assertTrue(
            any("Cold-start note: 5 GET /api/auth/session 499 interrupt span(s) subsequently recovered" in d for d in res_ok.details),
            f"Unexpected details: {res_ok.details}",
        )
        (self.logs_dir / "server.trace.ndjson.1").unlink()

        # 1b. Positive boundary: recovery starting at exact cold_end_ns + 65s (75 + 65 = 140.0s) -> PASS.
        self._write_trace(
            "server.trace.ndjson",
            [
                *_auth_tree("tid-auth-edge", 30.25),
                _make_span(
                    "environment.auth.session",
                    tag="Success",
                    trace_id="tid-auth-edge",
                    span_id="ok-edge",
                    parent_span_id="s-http-retry-edge",
                    end_ns=self._ns(140.05),
                    duration_ms=50.0,
                ),
            ],
        )
        res_rec_edge = self._run_check_traces(max_probe_s=60.0)
        self.assertEqual(res_rec_edge.status, "PASS", f"Expected PASS at exact cold_end_ns+65s, got {res_rec_edge}")

        # 2. Negative: Unrecovered (no subsequent environment.auth.session Success) -> all 5 WARN.
        self._write_trace("server.trace.ndjson", _auth_tree("tid-auth-norec", 30.25))
        res_norec = self._run_check_traces()
        self.assertEqual(res_norec.status, "WARN")
        self.assertIn("5 non-success/warning span(s)", res_norec.summary, f"Unexpected: {res_norec}")

        # 2b. Negative: Later environment.auth.session Success in a DIFFERENT traceId (unrelated client)
        #     MUST NOT suppress an unrecovered 499 in another trace -> all 5 WARN.
        self._write_trace(
            "server.trace.ndjson",
            [
                *_auth_tree("tid-auth-other-1", 30.25),
                _make_span("environment.auth.session", tag="Success", trace_id="tid-auth-other-2", span_id="ok-other", parent_span_id="other-http", end_ns=self._ns(30.93)),
            ],
        )
        res_diff_tid = self._run_check_traces()
        self.assertEqual(res_diff_tid.status, "WARN")
        self.assertIn("5 non-success/warning span(s)", res_diff_tid.summary, f"Unexpected: {res_diff_tid}")

        # 2c. Negative: Same-trace Success that is a DIRECT CHILD or MULTI-HOP DESCENDANT of the 499 root
        #     (including through a fast-pathed Success intermediate span, same file or rotated .1)
        #     MUST NOT self-recover -> all 5 WARN.
        for label, psid in (("direct-child", "s-http"), ("multi-hop-descendant", "s-sess")):
            self._write_trace(
                "server.trace.ndjson",
                [
                    *_auth_tree(f"tid-self-{label}", 30.25),
                    _make_span(
                        "environment.auth.session",
                        tag="Success",
                        trace_id=f"tid-self-{label}",
                        span_id="ok-desc",
                        parent_span_id=psid,
                        end_ns=self._ns(30.93),
                        duration_ms=50.0,
                    ),
                ],
            )
            res_desc = self._run_check_traces()
            self.assertEqual(res_desc.status, "WARN", f"Expected WARN for {label} self-recovery, got {res_desc}")
            self.assertIn("5 non-success/warning span(s)", res_desc.summary)

        # 2c-ii. Negative: 499 root -> fast-pathed Success intermediate -> environment.auth.session Success
        #        (both same file and split across rotated .1 -> active) MUST NOT self-recover -> all 5 WARN.
        mid_span_same = _make_span(
            "Middleware.wrap",
            tag="Success",
            trace_id="tid-self-mid-same",
            span_id="s-mid",
            parent_span_id="s-http",
            end_ns=self._ns(30.95),
            duration_ms=680.0,
        )
        ok_under_mid_same = _make_span(
            "environment.auth.session",
            tag="Success",
            trace_id="tid-self-mid-same",
            span_id="ok-under-mid",
            parent_span_id="s-mid",
            end_ns=self._ns(30.93),
            duration_ms=50.0,
        )
        self._write_trace(
            "server.trace.ndjson",
            [*_auth_tree("tid-self-mid-same", 30.25), mid_span_same, ok_under_mid_same],
        )
        res_mid_same = self._run_check_traces()
        self.assertEqual(res_mid_same.status, "WARN", f"Success-intermediate descendant must WARN, got {res_mid_same}")
        self.assertIn("5 non-success/warning span(s)", res_mid_same.summary)

        mid_span_rot = _make_span(
            "Middleware.wrap",
            tag="Success",
            trace_id="tid-self-mid-rot",
            span_id="s-mid-rot",
            parent_span_id="s-http",
            end_ns=self._ns(30.95),
            duration_ms=680.0,
        )
        ok_under_mid_rot = _make_span(
            "environment.auth.session",
            tag="Success",
            trace_id="tid-self-mid-rot",
            span_id="ok-under-mid-rot",
            parent_span_id="s-mid-rot",
            end_ns=self._ns(30.93),
            duration_ms=50.0,
        )
        self._write_trace(
            "server.trace.ndjson.1",
            [*_auth_tree("tid-self-mid-rot", 30.25), mid_span_rot],
            mtime_offset_s=31.0,
        )
        self._write_trace("server.trace.ndjson", [ok_under_mid_rot], mtime_offset_s=35.0)
        res_mid_rot = self._run_check_traces()
        self.assertEqual(res_mid_rot.status, "WARN", f"Rotated Success-intermediate descendant must WARN, got {res_mid_rot}")
        self.assertIn("5 non-success/warning span(s)", res_mid_rot.summary)
        (self.logs_dir / "server.trace.ndjson.1").unlink()

        # 2c-iii. Negative: Corrupt line referencing candidate 499 traceId (literal OR JSON \uXXXX-escaped),
        #         JSON \uXXXX-escaped Success intermediate, duplicate spanId parent overwrite attempt
        #         (both otlp-span and duplicate effect-span), and semantically corrupt effect-span
        #         (exit: "Success" / non-numeric endTimeUnixNano) ALL fail closed -> all 5 WARN.
        self._write_trace(
            "server.trace.ndjson",
            [
                *_auth_tree("tid-self-corrupt", 30.25),
                '{"type":"effect-span","traceId":"tid-self-corrupt","truncated',
                _make_span(
                    "environment.auth.session",
                    tag="Success",
                    trace_id="tid-self-corrupt",
                    span_id="ok-corrupt",
                    parent_span_id="s-http-2",
                    end_ns=self._ns(30.93),
                    duration_ms=50.0,
                ),
            ],
        )
        res_corrupt_auth = self._run_check_traces()
        self.assertEqual(res_corrupt_auth.status, "WARN", f"Corrupt line in 499 trace must fail closed, got {res_corrupt_auth}")
        self.assertIn("5 non-success/warning span(s)", res_corrupt_auth.summary)

        # JSON-escaped traceId (\u0074 = 't') on Success intermediate span must still be resolved as descendant -> WARN.
        esc_mid = _make_span(
            "Middleware.wrap",
            tag="Success",
            trace_id="tid-self-esc-mid",
            span_id="s-mid-esc",
            parent_span_id="s-http",
            end_ns=self._ns(30.95),
            duration_ms=680.0,
        ).replace('"tid-self-esc-mid"', '"\\u0074id-self-esc-mid"')
        self._write_trace(
            "server.trace.ndjson",
            [
                *_auth_tree("tid-self-esc-mid", 30.25),
                esc_mid,
                _make_span(
                    "environment.auth.session",
                    tag="Success",
                    trace_id="tid-self-esc-mid",
                    span_id="ok-esc-mid",
                    parent_span_id="s-mid-esc",
                    end_ns=self._ns(30.93),
                    duration_ms=50.0,
                ),
            ],
        )
        res_esc_mid = self._run_check_traces()
        self.assertEqual(res_esc_mid.status, "WARN", f"JSON-escaped traceId intermediate must WARN, got {res_esc_mid}")
        self.assertIn("5 non-success/warning span(s)", res_esc_mid.summary)

        # Truncated corrupt line with JSON-escaped traceId must fail closed -> WARN.
        self._write_trace(
            "server.trace.ndjson",
            [
                *_auth_tree("tid-self-esc-corrupt", 30.25),
                '{"type":"effect-span","traceId":"\\u0074id-self-esc-corrupt","truncated',
                _make_span(
                    "environment.auth.session",
                    tag="Success",
                    trace_id="tid-self-esc-corrupt",
                    span_id="ok-esc-corrupt",
                    parent_span_id="s-http-2",
                    end_ns=self._ns(30.93),
                    duration_ms=50.0,
                ),
            ],
        )
        res_esc_corrupt = self._run_check_traces()
        self.assertEqual(res_esc_corrupt.status, "WARN", f"Escaped corrupt line must fail closed, got {res_esc_corrupt}")
        self.assertIn("5 non-success/warning span(s)", res_esc_corrupt.summary)

        # Duplicate spanId from otlp-span OR second effect-span CANNOT overwrite real parent link -> WARN.
        for dup_label, dup_line in (
            (
                "otlp-span",
                json.dumps(
                    {
                        "type": "otlp-span",
                        "name": "Middleware.wrap",
                        "traceId": "tid-self-dup-otlp-span",
                        "spanId": "s-mid-dup",
                        "parentSpanId": "unrelated-parent",
                        "startTimeUnixNano": str(self._ns(30.27)),
                        "endTimeUnixNano": str(self._ns(30.95)),
                    },
                    separators=(",", ":"),
                ),
            ),
            (
                "effect-span",
                _make_span(
                    "Middleware.wrap",
                    tag="Success",
                    trace_id="tid-self-dup-effect-span",
                    span_id="s-mid-dup",
                    parent_span_id="unrelated-parent",
                    end_ns=self._ns(30.95),
                    duration_ms=680.0,
                ),
            ),
        ):
            tid_dup = f"tid-self-dup-{dup_label}"
            self._write_trace(
                "server.trace.ndjson",
                [
                    *_auth_tree(tid_dup, 30.25),
                    _make_span(
                        "Middleware.wrap",
                        tag="Success",
                        trace_id=tid_dup,
                        span_id="s-mid-dup",
                        parent_span_id="s-http",
                        end_ns=self._ns(30.95),
                        duration_ms=680.0,
                    ),
                    dup_line,
                    _make_span(
                        "environment.auth.session",
                        tag="Success",
                        trace_id=tid_dup,
                        span_id="ok-dup",
                        parent_span_id="s-mid-dup",
                        end_ns=self._ns(30.93),
                        duration_ms=50.0,
                    ),
                ],
            )
            res_dup = self._run_check_traces()
            self.assertEqual(res_dup.status, "WARN", f"Duplicate {dup_label} spanId must not overwrite parent link, got {res_dup}")
            self.assertIn("5 non-success/warning span(s)", res_dup.summary)

        # Semantically corrupt effect-span in candidate trace (exit: "Success", exit: {}, exit._tag: 123,
        # non-numeric endTimeUnixNano, whitespace-only parentSpanId: "   ") -> fail closed WARN.
        for sem_idx, bad_sem_obj in enumerate(
            (
                {
                    "type": "effect-span",
                    "name": "Middleware.wrap",
                    "traceId": "tid-self-sem-0",
                    "spanId": "s-sem",
                    "parentSpanId": "s-http-2",
                    "startTimeUnixNano": str(self._ns(30.27)),
                    "endTimeUnixNano": str(self._ns(30.95)),
                    "exit": "Success",
                },
                {
                    "type": "effect-span",
                    "name": "Middleware.wrap",
                    "traceId": "tid-self-sem-1",
                    "spanId": "s-sem",
                    "parentSpanId": "s-http-2",
                    "startTimeUnixNano": str(self._ns(30.27)),
                    "endTimeUnixNano": "not-a-number",
                    "exit": {"_tag": "Success"},
                },
                {
                    "type": "effect-span",
                    "name": "Middleware.wrap",
                    "traceId": "tid-self-sem-2",
                    "spanId": "s-sem",
                    "parentSpanId": "s-http-2",
                    "startTimeUnixNano": str(self._ns(30.27)),
                    "endTimeUnixNano": str(self._ns(30.95)),
                    "exit": {},
                },
                {
                    "type": "effect-span",
                    "name": "Middleware.wrap",
                    "traceId": "tid-self-sem-3",
                    "spanId": "s-sem",
                    "parentSpanId": "s-http-2",
                    "startTimeUnixNano": str(self._ns(30.27)),
                    "endTimeUnixNano": str(self._ns(30.95)),
                    "exit": {"_tag": 123},
                },
                {
                    "type": "effect-span",
                    "name": "Middleware.wrap",
                    "traceId": "tid-self-sem-4",
                    "spanId": "s-sem",
                    "parentSpanId": "   ",
                    "startTimeUnixNano": str(self._ns(30.27)),
                    "endTimeUnixNano": str(self._ns(30.95)),
                    "exit": {"_tag": "Success"},
                },
            )
        ):
            tid_sem = f"tid-self-sem-{sem_idx}"
            self._write_trace(
                "server.trace.ndjson",
                [
                    *_auth_tree(tid_sem, 30.25),
                    json.dumps(bad_sem_obj, separators=(",", ":")),
                    _make_span(
                        "environment.auth.session",
                        tag="Success",
                        trace_id=tid_sem,
                        span_id="ok-sem",
                        parent_span_id="s-http-2",
                        end_ns=self._ns(30.93),
                        duration_ms=50.0,
                    ),
                ],
            )
            res_sem = self._run_check_traces()
            self.assertEqual(res_sem.status, "WARN", f"Semantically corrupt case {sem_idx} must fail closed, got {res_sem}")
            expected_warns = 6 if sem_idx == 3 else 5
            self.assertIn(f"{expected_warns} non-success/warning span(s)", res_sem.summary)

        # Unattributable truncated corrupt line (missing traceId entirely) MUST fail closed -> all 5 WARN.
        self._write_trace(
            "server.trace.ndjson",
            [
                *_auth_tree("tid-self-trunc-notid", 30.25),
                '{"type":"effect-span","name":"Mid',
                _make_span(
                    "environment.auth.session",
                    tag="Success",
                    trace_id="tid-self-trunc-notid",
                    span_id="ok-trunc-notid",
                    parent_span_id="s-http-2",
                    end_ns=self._ns(30.93),
                    duration_ms=50.0,
                ),
            ],
        )
        res_trunc_notid = self._run_check_traces()
        self.assertEqual(res_trunc_notid.status, "WARN", f"Truncated line missing traceId must fail closed, got {res_trunc_notid}")
        self.assertIn("5 non-success/warning span(s)", res_trunc_notid.summary)

        # Conflicting duplicate spanId in interrupted_span_parents MUST NOT hijack descendant suppression!
        # Case A (leaf conflict): unrelated sqlite with spanId="s-sql" and parentSpanId="unrelated-root"
        # alongside the 499 tree's sqlite (spanId="s-sql", parentSpanId="s-ver") -> neither conflicting s-sql suppressed (2 WARN).
        self._write_trace(
            "server.trace.ndjson",
            [
                _make_span("sqlite", tag="Interrupted", cause=clean_cause, trace_id="tid-dup-int-leaf", span_id="s-sql", parent_span_id="unrelated-root", end_ns=self._ns(30.249)),
                *_auth_tree("tid-dup-int-leaf", 30.25),
                _make_span("environment.auth.session", tag="Success", trace_id="tid-dup-int-leaf", span_id="ok-dup-leaf", parent_span_id="s-http-2", end_ns=self._ns(30.93), duration_ms=50.0),
            ],
        )
        res_dup_leaf = self._run_check_traces()
        self.assertEqual(res_dup_leaf.status, "WARN", f"Conflicting duplicate leaf spanId must WARN, got {res_dup_leaf}")
        self.assertIn("2 non-success/warning span(s)", res_dup_leaf.summary, f"Unexpected: {res_dup_leaf}")

        # Case B (intermediate conflict): duplicate s-ver with conflicting parent blocks both s-ver spans AND child s-sql (3 WARN).
        self._write_trace(
            "server.trace.ndjson",
            [
                _make_span("SessionStore.verify", tag="Interrupted", cause=clean_cause, trace_id="tid-dup-int-mid", span_id="s-ver", parent_span_id="unrelated-root", end_ns=self._ns(30.249)),
                *_auth_tree("tid-dup-int-mid", 30.25),
                _make_span("environment.auth.session", tag="Success", trace_id="tid-dup-int-mid", span_id="ok-dup-mid", parent_span_id="s-http-2", end_ns=self._ns(30.93), duration_ms=50.0),
            ],
        )
        res_dup_mid = self._run_check_traces()
        self.assertEqual(res_dup_mid.status, "WARN", f"Conflicting duplicate intermediate spanId must WARN, got {res_dup_mid}")
        self.assertIn("3 non-success/warning span(s)", res_dup_mid.summary, f"Unexpected: {res_dup_mid}")

        # Case C (same-parent duplicate root spanId): HTTP 500 interrupt sharing 499 root's exact spanId AND parentSpanId
        # MUST mark root_key conflicting and fail closed -> all 6 WARN!
        self._write_trace(
            "server.trace.ndjson",
            [
                *_auth_tree("tid-dup-same-parent", 30.25),
                _make_span(
                    "GET",
                    tag="Interrupted",
                    cause=clean_cause,
                    trace_id="tid-dup-same-parent",
                    span_id="s-http",
                    parent_span_id="db1923bf2567dcf8",
                    end_ns=self._ns(30.2545),
                    attributes={**valid_attrs, "http.response.status_code": 500},
                ),
                _make_span("environment.auth.session", tag="Success", trace_id="tid-dup-same-parent", span_id="ok-dup-sp", parent_span_id="s-http-2", end_ns=self._ns(30.93), duration_ms=50.0),
            ],
        )
        res_dup_sp = self._run_check_traces()
        self.assertEqual(res_dup_sp.status, "WARN", f"Same-parent duplicate root spanId must fail closed, got {res_dup_sp}")
        self.assertIn("6 non-success/warning span(s)", res_dup_sp.summary, f"Unexpected: {res_dup_sp}")

        # Case D (JSON-escaped "type":"\u0065ffect-span" Failure in Pass 1 — even mentioning "otlp-span" in cause!):
        # Pass 1 MUST NOT fast-skip lines with \u; must parse & taint the trace -> all 6 WARN!
        esc_fail = _make_span(
            "SessionStore.verify",
            tag="Failure",
            cause="SqlError: locked (not an otlp-span)",
            trace_id="tid-esc-type-fail",
            span_id="s-esc-fail",
            parent_span_id="s-get",
            end_ns=self._ns(30.2505),
        ).replace('"effect-span"', '"\\u0065ffect-span"')
        self._write_trace(
            "server.trace.ndjson",
            [
                *_auth_tree("tid-esc-type-fail", 30.25),
                esc_fail,
                _make_span("environment.auth.session", tag="Success", trace_id="tid-esc-type-fail", span_id="ok-esc-fail", parent_span_id="s-http-2", end_ns=self._ns(30.93), duration_ms=50.0),
            ],
        )
        res_esc_fail = self._run_check_traces()
        self.assertEqual(res_esc_fail.status, "WARN", f"Escaped effect-span Failure must taint trace, got {res_esc_fail}")
        self.assertIn("6 non-success/warning span(s)", res_esc_fail.summary, f"Unexpected: {res_esc_fail}")

        # 2d. Negative: Same-trace Success with missing/zero/inverted startTimeUnixNano, OR finishing before
        #     the 499 ends (rec_end_ns < root_end_ns), OR starting before root_end_ns (both before root_start_ns
        #     and overlapping root_start_ns < rec_start_ns < root_end_ns), OR starting past cold_end_ns + 65s (+140.5s) -> ALL 5 WARN.
        bad_rec_spans = [
            json.dumps(
                {
                    "type": "effect-span",
                    "name": "environment.auth.session",
                    "traceId": "tid-bad-rec-0",
                    "spanId": "ok-nostart",
                    "parentSpanId": "s-http-2",
                    "endTimeUnixNano": str(self._ns(31.0)),
                    "exit": {"_tag": "Success"},
                },
                separators=(",", ":"),
            ),
            json.dumps(
                {
                    "type": "effect-span",
                    "name": "environment.auth.session",
                    "traceId": "tid-bad-rec-1",
                    "spanId": "ok-inv",
                    "parentSpanId": "s-http-2",
                    "startTimeUnixNano": str(self._ns(32.0)),
                    "endTimeUnixNano": str(self._ns(31.0)),
                    "exit": {"_tag": "Success"},
                },
                separators=(",", ":"),
            ),
            # Finishes before 499 root ends (+30.253 < +30.254)
            _make_span(
                "environment.auth.session",
                tag="Success",
                trace_id="tid-bad-rec-2",
                span_id="ok-early-end",
                parent_span_id="s-http-2",
                end_ns=self._ns(30.253),
                duration_ms=2.0,
            ),
            # Started before 499 root started (+30.200 < +30.242) even though ended after
            _make_span(
                "environment.auth.session",
                tag="Success",
                trace_id="tid-bad-rec-3",
                span_id="ok-early-start",
                parent_span_id="s-http-2",
                end_ns=self._ns(31.0),
                duration_ms=800.0,
            ),
            # Overlapping retry start: root_start (+30.242) < rec_start (+30.250) < root_end (+30.254) < rec_end (+30.930)
            _make_span(
                "environment.auth.session",
                tag="Success",
                trace_id="tid-bad-rec-4",
                span_id="ok-overlap-start",
                parent_span_id="s-http-2",
                end_ns=self._ns(30.93),
                duration_ms=680.0,
            ),
            # Starts past cold_end_ns + 65s (+140.5s > 75 + 65 = 140s)
            _make_span(
                "environment.auth.session",
                tag="Success",
                trace_id="tid-bad-rec-5",
                span_id="ok-way-late",
                parent_span_id="s-http-2",
                end_ns=self._ns(141.0),
                duration_ms=500.0,
            ),
        ]
        for idx, bad_rec in enumerate(bad_rec_spans):
            self._write_trace(
                "server.trace.ndjson",
                [*_auth_tree(f"tid-bad-rec-{idx}", 30.25), bad_rec],
            )
            res_brec = self._run_check_traces(max_probe_s=60.0)
            self.assertEqual(res_brec.status, "WARN", f"Expected WARN for bad recovery case {idx}, got {res_brec}")
            self.assertIn("5 non-success/warning span(s)", res_brec.summary)

        # 3. Negative: Same-trace Success finishing BEFORE the 499 root started -> all 5 WARN.
        self._write_trace(
            "server.trace.ndjson",
            [
                _make_span("environment.auth.session", tag="Success", trace_id="tid-auth-early-only", span_id="ok-early", parent_span_id="s-http-early", end_ns=self._ns(10.0)),
                *_auth_tree("tid-auth-early-only", 30.25),
            ],
        )
        res_bad_rec = self._run_check_traces()
        self.assertEqual(res_bad_rec.status, "WARN")
        self.assertIn("5 non-success/warning span(s)", res_bad_rec.summary, f"Unexpected: {res_bad_rec}")

        # 4. Negative: Post-cold-start (+120s > cold_window 75s) even WITH same-trace recovery -> all 5 WARN.
        self._write_trace(
            "server.trace.ndjson",
            [
                *_auth_tree("tid-auth-late", 120.0),
                _make_span("environment.auth.session", tag="Success", trace_id="tid-auth-late", span_id="ok-late", parent_span_id="s-http-late2", end_ns=self._ns(125.0)),
            ],
        )
        res_late = self._run_check_traces(max_probe_s=60.0)
        self.assertEqual(res_late.status, "WARN")
        self.assertIn("5 non-success/warning span(s)", res_late.summary, f"Unexpected: {res_late}")

        # 5. Negative: Bad HTTP attrs (status != 499, bool status, missing status, wrong path/route/method) -> all 5 WARN.
        bad_attr_cases = [
            {**valid_attrs, "http.response.status_code": 500},
            {**valid_attrs, "http.response.status_code": True},
            {"http.request.method": "GET", "url.path": "/api/auth/session"},
            {**valid_attrs, "url.path": "/api/auth/login", "http.route": "/api/auth/login"},
            {**valid_attrs, "http.route": "/api/other"},
            {**valid_attrs, "http.request.method": "POST"},
        ]
        for idx, bad_attrs in enumerate(bad_attr_cases):
            self._write_trace(
                "server.trace.ndjson",
                [
                    *_auth_tree(f"tid-bad-attr-{idx}", 30.25, attrs=bad_attrs),
                    _make_span("environment.auth.session", tag="Success", trace_id=f"tid-bad-attr-{idx}", span_id="ok", parent_span_id="s-http-2", end_ns=self._ns(35.0)),
                ],
            )
            res_attr = self._run_check_traces()
            self.assertEqual(res_attr.status, "WARN", f"Expected WARN for attrs={bad_attrs!r}, got {res_attr}")
            self.assertIn("5 non-success/warning span(s)", res_attr.summary, f"attrs={bad_attrs!r}: {res_attr}")

        # 6. Negative: Failure/Die in same trace taints all 5 spans even with same-trace Success -> 6 WARN (5 + Failure).
        self._write_trace(
            "server.trace.ndjson",
            [
                *_auth_tree(
                    "tid-auth-tainted",
                    30.25,
                    extra_spans=[
                        _make_span("SessionStore.verify", tag="Failure", cause="SqlError: locked", trace_id="tid-auth-tainted", span_id="s-fail", parent_span_id="s-get", end_ns=self._ns(30.2505)),
                    ],
                ),
                _make_span("environment.auth.session", tag="Success", trace_id="tid-auth-tainted", span_id="ok", parent_span_id="s-http-2", end_ns=self._ns(35.0)),
            ],
        )
        res_taint = self._run_check_traces()
        self.assertEqual(res_taint.status, "WARN")
        self.assertIn("6 non-success/warning span(s)", res_taint.summary, f"Unexpected: {res_taint}")

        # 7. Negative: Non-clean interrupt cause, orphan sqlite, unexpected descendant name -> WARN.
        self._write_trace(
            "server.trace.ndjson",
            [
                *_auth_tree(
                    "tid-auth-extra",
                    30.25,
                    extra_spans=[
                        _make_span("UnexpectedHandler.write", tag="Interrupted", cause=clean_cause, trace_id="tid-auth-extra", span_id="s-unexp", parent_span_id="s-sess", end_ns=self._ns(30.251)),
                    ],
                ),
                _make_span("environment.auth.session", tag="Success", trace_id="tid-auth-extra", span_id="ok", parent_span_id="s-http-2", end_ns=self._ns(35.0)),
                _make_span("sqlite", tag="Interrupted", cause=clean_cause, trace_id="tid-orphan-sql", span_id="s-orph", parent_span_id=None, end_ns=self._ns(30.25)),
                _make_span("GET", tag="Interrupted", cause="InterruptError: Fiber #9 interrupted with error", trace_id="tid-nonclean", span_id="s-nc", end_ns=self._ns(30.25), attributes=valid_attrs),
                _make_span("environment.auth.session", tag="Success", trace_id="tid-nonclean", span_id="ok-nc", parent_span_id="s-http-2", end_ns=self._ns(35.0)),
            ],
        )
        res_extra = self._run_check_traces()
        self.assertEqual(res_extra.status, "WARN")
        # 5 valid auth spans suppressed; 3 remain: UnexpectedHandler.write + orphan sqlite + non-clean GET
        self.assertIn("3 non-success/warning span(s)", res_extra.summary, f"Unexpected: {res_extra}")
        joined_extra = "\n".join(res_extra.details)
        self.assertIn("UnexpectedHandler.write", joined_extra)
        self.assertIn("Interrupted sqlite", joined_extra)
        self.assertIn("Interrupted GET", joined_extra)

        # 8. Negative: Same 5-span tree in desktop.trace.ndjson MUST NOT be suppressed -> 5 WARN.
        (self.logs_dir / "server.trace.ndjson").unlink()
        self._write_trace(
            "desktop.trace.ndjson",
            [
                *_auth_tree("tid-desk-499", 30.25),
                _make_span("environment.auth.session", tag="Success", trace_id="tid-desk-499", span_id="ok", parent_span_id="s-http-2", end_ns=self._ns(35.0)),
            ],
        )
        res_desk = self._run_check_traces()
        self.assertEqual(res_desk.status, "WARN")
        self.assertIn("5 non-success/warning span(s)", res_desk.summary, f"Unexpected: {res_desk}")

        # 9. Rescan hardening (auth499): brace-wrapped corrupt Success & otlp-span lines, \/-escaped
        #    self-recovery parent link, and trailing EOF corrupt line MUST fail closed; pre-session
        #    corrupt line cleared by a valid pre-session span MUST still allow recovery.
        (self.logs_dir / "desktop.trace.ndjson").unlink()
        for bad_auth_line in (
            '{"type":"effect-span","traceId":BROKEN,"exit":{"_tag":"Success"},"endTimeUnixNano":"' + str(self._ns(31.0)) + '"}',
            '{"type":"otlp-span","traceId":BROKEN}',
        ):
            self._write_trace(
                "server.trace.ndjson",
                [
                    *_auth_tree("tid-auth-corrupt", 30.25),
                    bad_auth_line,
                    _make_span("environment.auth.session", tag="Success", trace_id="tid-auth-corrupt", span_id="ok", parent_span_id="s-http-2", end_ns=self._ns(35.0)),
                ],
            )
            with mock.patch.object(
                t3v, "_open_trace_files_for_session", wraps=t3v._open_trace_files_for_session
            ) as open_spy_a:
                res_ac = self._run_check_traces()
            srv_opens = [c for c in open_spy_a.call_args_list if c.args and c.args[0] == "server.trace.ndjson"]
            self.assertEqual(len(srv_opens), 2, f"Expected auth499 rescan for {bad_auth_line!r}")
            self.assertEqual(res_ac.status, "WARN", f"Expected fail-closed WARN for {bad_auth_line!r}, got {res_ac}")
            self.assertIn("5 non-success/warning span(s)", res_ac.summary)

        # \/-escaped traceId hiding a self-recovery Success intermediate under the 499 root -> FAIL CLOSED.
        self._write_trace(
            "server.trace.ndjson",
            [
                *_auth_tree("tid/auth-slash", 30.25),
                '{"type":"effect-span","name":"Wrapper","traceId":"tid\\/auth-slash","spanId":"s-mid","parentSpanId":"s-http","startTimeUnixNano":"' + str(self._ns(31.0)) + '","endTimeUnixNano":"' + str(self._ns(32.0)) + '","exit":{"_tag":"Success"},"attributes":{}}',
                _make_span("environment.auth.session", tag="Success", trace_id="tid/auth-slash", span_id="ok", parent_span_id="s-mid", end_ns=self._ns(35.0)),
            ],
        )
        res_slash_auth = self._run_check_traces()
        self.assertEqual(res_slash_auth.status, "WARN", f"Escaped slash intermediate must fail closed: {res_slash_auth}")
        self.assertIn("5 non-success/warning span(s)", res_slash_auth.summary)

        # Pre-session corrupt line cleared by valid pre-session span -> recovery still PASSES!
        self._write_trace(
            "server.trace.ndjson",
            [
                '{"prev_crash_line":',
                _make_span("PrevSession.op", tag="Success", trace_id="t-old", span_id="old1", end_ns=self._ns(-5.0)),
                *_auth_tree("tid-auth-presess", 30.25),
                _make_span("environment.auth.session", tag="Success", trace_id="tid-auth-presess", span_id="ok", parent_span_id="s-http-2", end_ns=self._ns(35.0)),
            ],
        )
        res_pre_auth = self._run_check_traces()
        self.assertEqual(res_pre_auth.status, "PASS", f"Pre-session corrupt line should not block auth499 recovery: {res_pre_auth}")

        # Trailing in-session corrupt EOF line -> FAILS CLOSED!
        self._write_trace(
            "server.trace.ndjson",
            [
                *_auth_tree("tid-auth-eof", 30.25),
                _make_span("environment.auth.session", tag="Success", trace_id="tid-auth-eof", span_id="ok", parent_span_id="s-http-2", end_ns=self._ns(35.0)),
                '{"type":"effect-span","partial_eof":',
            ],
        )
        res_eof_auth = self._run_check_traces()
        self.assertEqual(res_eof_auth.status, "WARN")
        self.assertIn("5 non-success/warning span(s)", res_eof_auth.summary)

        # Out-of-order corrupt-Success(T+5s), escaped timestamp key, scientific timestamp, and <torn>\0\0{valid}
        # before pre-session span(T-5s) -> ALL FAIL CLOSED!
        for bad_ooo_auth in (
            '{"type":"effect-span","traceId":BROKEN,"exit":{"_tag":"Success"},"endTimeUnixNano":"' + str(self._ns(5.0)) + '"}',
            '{"type":"effect-span","traceId":BROKEN,"\\u0065ndTimeUnixNano":"' + str(self._ns(5.0)) + '"}',
            '{"type":"effect-span","traceId":BROKEN,"endTimeUnixNano":1.85e18}',
            '{"type":"effect-span","traceId":"tid-auth-ooo","spanId":"s-mid","truncated\x00\x00'
            + _make_span("Health.ok", tag="Success", trace_id="t-ok-a", span_id="ok0", end_ns=self._ns(29.0)),
        ):
            self._write_trace(
                "server.trace.ndjson",
                [
                    bad_ooo_auth,
                    _make_span("PrevSession.op", tag="Success", trace_id="t-old-a", span_id="old1", end_ns=self._ns(-5.0)),
                    *_auth_tree("tid-auth-ooo", 30.25),
                    _make_span("environment.auth.session", tag="Success", trace_id="tid-auth-ooo", span_id="ok", parent_span_id="s-http-2", end_ns=self._ns(35.0)),
                ],
            )
            res_ooo_auth = self._run_check_traces()
            self.assertEqual(res_ooo_auth.status, "WARN", f"Must fail closed in auth499 for {bad_ooo_auth!r}: {res_ooo_auth}")
            self.assertIn("5 non-success/warning span(s)", res_ooo_auth.summary)

        # Cross-file EOF latch: torn line at EOF of rotated .1 followed by pre-session span in active file -> FAILS CLOSED!
        self._write_trace("server.trace.ndjson.1", ['{"torn_in_rotated_1":'], mtime_offset_s=5.0)
        self._write_trace(
            "server.trace.ndjson",
            [
                _make_span("PrevSession.op", tag="Success", trace_id="t-old-a2", span_id="old1", end_ns=self._ns(-5.0)),
                *_auth_tree("tid-auth-xfile", 30.25),
                _make_span("environment.auth.session", tag="Success", trace_id="tid-auth-xfile", span_id="ok", parent_span_id="s-http-2", end_ns=self._ns(35.0)),
            ],
            mtime_offset_s=36.0,
        )
        res_xfile_auth = self._run_check_traces()
        self.assertEqual(res_xfile_auth.status, "WARN", f"Torn EOF in rotated .1 must latch across files in auth499: {res_xfile_auth}")
        self.assertIn("5 non-success/warning span(s)", res_xfile_auth.summary)
        (self.logs_dir / "server.trace.ndjson.1").unlink()

    def test_first_tick_sub_noticeable_event_loop_stall_downgraded_and_fails_closed(self) -> None:
        def _stall_line(offset_s: float, delay_ms: int, rss_mb: int = 343) -> str:
            ts = (self.started_at + timedelta(seconds=offset_s)).isoformat().replace("+00:00", "Z")
            return json.dumps(
                {"time": ts, "delayMaxMs": delay_ms, "rssMb": rss_mb},
                separators=(",", ":"),
            )

        # Keep server.trace.ndjson clean with 1 Success span so check_traces exercises stall logic cleanly.
        self._write_trace(
            "server.trace.ndjson",
            [_make_span("health.ping", tag="Success", trace_id="tid-ok", span_id="s1", end_ns=self._ns(5.0))],
        )

        # 1. Positive: Live observed 2349ms single stall at +30.241s, regular first tick at +60.5s,
        #    and exact upper boundary 4999ms at +65.0s -> PASS + Cold-start note.
        for offset_s, delay_ms in ((30.241, 2349), (60.5, 2800), (65.0, 4999)):
            self._write_trace("event-loop-stalls.ndjson", [_stall_line(offset_s, delay_ms, 343)], mtime_offset_s=offset_s + 1.0)
            res_ok = self._run_check_traces()
            self.assertEqual(res_ok.status, "PASS", f"Expected PASS at +{offset_s}s/{delay_ms}ms, got {res_ok}")
            self.assertTrue(
                any(f"Cold-start note: 1 sub-noticeable event-loop stall during startup window ({delay_ms}ms" in d for d in res_ok.details),
                f"Unexpected details: {res_ok.details}",
            )

        # 2. Negative: Exact 5000ms (noticeable threshold) at +30.0s -> WARN.
        self._write_trace("event-loop-stalls.ndjson", [_stall_line(30.0, 5000, 343)], mtime_offset_s=31.0)
        res_5k = self._run_check_traces()
        self.assertEqual(res_5k.status, "WARN", f"Expected WARN at 5000ms, got {res_5k}")
        self.assertTrue(any("event-loop-stalls.ndjson: 1 stall(s)" in d for d in res_5k.details))

        # 3. Negative: Missing / zero delayMaxMs at +30.0s -> WARN (fail closed).
        self._write_trace("event-loop-stalls.ndjson", [_stall_line(30.0, 0, 343)], mtime_offset_s=31.0)
        res_zero = self._run_check_traces()
        self.assertEqual(res_zero.status, "WARN", f"Expected WARN for 0ms stall, got {res_zero}")

        # 4. Negative: 2 stalls both < 5000ms within +65.0s -> WARN.
        self._write_trace(
            "event-loop-stalls.ndjson",
            [_stall_line(30.2, 1200, 310), _stall_line(60.2, 2100, 343)],
            mtime_offset_s=61.0,
        )
        res_two = self._run_check_traces()
        self.assertEqual(res_two.status, "WARN", f"Expected WARN for 2 stalls, got {res_two}")
        self.assertTrue(any("event-loop-stalls.ndjson: 2 stall(s)" in d for d in res_two.details))

        # 5. Negative: Single stall < 5000ms AFTER +65.0s (+65.5s) -> WARN.
        self._write_trace("event-loop-stalls.ndjson", [_stall_line(65.5, 2349, 343)], mtime_offset_s=66.0)
        res_late = self._run_check_traces()
        self.assertEqual(res_late.status, "WARN", f"Expected WARN at +65.5s, got {res_late}")
        self.assertTrue(any("event-loop-stalls.ndjson: 1 stall(s)" in d for d in res_late.details))

        # 6. Negative: Damaged/corrupt/unparseable-time sibling line (uncertain_lines > 0) MUST prevent
        #    downgrading even a sub-noticeable startup stall -> WARN!
        for bad_sibling in (
            "{corrupt-json-line",
            json.dumps({"time": "not-an-iso-timestamp", "delayMaxMs": 9500}),
            json.dumps({"delayMaxMs": 9500}),
            json.dumps({"time": 123456, "delayMaxMs": 9500}),
        ):
            self._write_trace(
                "event-loop-stalls.ndjson",
                [_stall_line(30.241, 2349, 343), bad_sibling],
                mtime_offset_s=31.0,
            )
            res_uncertain = self._run_check_traces()
            self.assertEqual(
                res_uncertain.status,
                "WARN",
                f"Expected WARN when damaged sibling {bad_sibling!r} present, got {res_uncertain}",
            )
            self.assertTrue(any("event-loop-stalls.ndjson: 1 stall(s)" in d for d in res_uncertain.details))
            self.assertTrue(any("Trace hygiene note (event-loop-stalls.ndjson):" in d for d in res_uncertain.details))

        # 7. Negative: NUL-recovered single sub-noticeable startup stall MUST NOT downgrade to cold-start note -> WARN!
        self._write_trace(
            "event-loop-stalls.ndjson",
            ["\x00\x00\x00" + _stall_line(30.241, 2349, 343)],
            mtime_offset_s=31.0,
        )
        res_nul = self._run_check_traces()
        self.assertEqual(res_nul.status, "WARN", f"NUL-recovered stall must WARN, got {res_nul}")
        self.assertTrue(any("event-loop-stalls.ndjson: 1 stall(s)" in d for d in res_nul.details))
        self.assertTrue(any("recovered 1 NUL-prefixed line(s)" in d for d in res_nul.details))

        # 8. Negative: Corrupt-only event-loop-stalls.ndjson (stall_count == 0, uncertain_lines > 0) -> WARN (never PASS)!
        for corrupt_only in (
            "{corrupt-json-only",
            json.dumps({"time": "bad-ts", "delayMaxMs": 9500}),
        ):
            self._write_trace("event-loop-stalls.ndjson", [corrupt_only], mtime_offset_s=31.0)
            res_corrupt_only = self._run_check_traces()
            self.assertEqual(res_corrupt_only.status, "WARN", f"Corrupt-only stalls must WARN, got {res_corrupt_only}")
            self.assertTrue(
                any("event-loop-stalls.ndjson: 1 unreadable/unparseable stall line(s)" in d for d in res_corrupt_only.details),
                f"Unexpected details: {res_corrupt_only.details}",
            )

        # 9. Negative: Unreadable event-loop-stalls.ndjson (chmod 0o000) -> WARN (never PASS)!
        stall_path = self._write_trace("event-loop-stalls.ndjson", [_stall_line(30.241, 2349, 343)], mtime_offset_s=31.0)
        os.chmod(stall_path, 0o000)
        try:
            res_unreadable = self._run_check_traces()
        finally:
            os.chmod(stall_path, 0o644)
        self.assertEqual(res_unreadable.status, "WARN", f"Unreadable stalls file must WARN, got {res_unreadable}")
        self.assertTrue(
            any("event-loop-stalls.ndjson: 1 unreadable/unparseable stall line(s)" in d for d in res_unreadable.details),
            f"Unexpected details: {res_unreadable.details}",
        )

        # 10. Positive: Pre-session corrupt line followed by a valid pre-session record (ts < started_at)
        #     resets uncertain_lines so a clean startup stall still downgrades cleanly -> PASS + Cold-start note.
        self._write_trace(
            "event-loop-stalls.ndjson",
            [
                "{corrupt-from-old-session",
                _stall_line(-120.0, 9500, 300),
                _stall_line(30.241, 2349, 343),
            ],
            mtime_offset_s=31.0,
        )
        res_presess_reset = self._run_check_traces()
        self.assertEqual(res_presess_reset.status, "PASS", f"Pre-session corrupt line before valid pre-session record should reset: {res_presess_reset}")
        self.assertTrue(
            any("Cold-start note: 1 sub-noticeable event-loop stall during startup window (2349ms" in d for d in res_presess_reset.details),
            f"Unexpected details: {res_presess_reset.details}",
        )

        # 10b. Positive: Pre-session NUL-recovered stall (ts < started_at) does NOT taint current session -> PASS + Cold-start note.
        self._write_trace(
            "event-loop-stalls.ndjson",
            [
                "\x00\x00\x00" + _stall_line(-60.0, 8800, 290),
                _stall_line(30.241, 2349, 343),
            ],
            mtime_offset_s=31.0,
        )
        res_presess_nul = self._run_check_traces()
        self.assertEqual(res_presess_nul.status, "PASS", f"Pre-session NUL-recovered stall should not taint current session: {res_presess_nul}")
        self.assertTrue(
            any("Cold-start note: 1 sub-noticeable event-loop stall during startup window (2349ms" in d for d in res_presess_nul.details),
            f"Unexpected details: {res_presess_nul.details}",
        )

        # 10c. Negative: Post-session corrupt line (AFTER valid pre-session record) still fails closed -> WARN!
        self._write_trace(
            "event-loop-stalls.ndjson",
            [
                _stall_line(-120.0, 9500, 300),
                "{corrupt-after-pre-session-record",
                _stall_line(30.241, 2349, 343),
            ],
            mtime_offset_s=31.0,
        )
        res_postsess_corrupt = self._run_check_traces()
        self.assertEqual(res_postsess_corrupt.status, "WARN", f"Post-session corrupt line must WARN: {res_postsess_corrupt}")
        self.assertTrue(any("event-loop-stalls.ndjson: 1 stall(s)" in d for d in res_postsess_corrupt.details))

        # 10d. Negative: Out-of-order pre-session timestamp appearing AFTER an in-session stall and post-session
        #      corrupt line MUST NOT clear post-session uncertain_lines -> WARN!
        self._write_trace(
            "event-loop-stalls.ndjson",
            [
                _stall_line(30.241, 2349, 343),
                "{corrupt-in-session",
                _stall_line(-10.0, 9500, 300),
            ],
            mtime_offset_s=31.0,
        )
        res_ooo_presess = self._run_check_traces()
        self.assertEqual(res_ooo_presess.status, "WARN", f"Out-of-order pre-session line after in-session stall must not clear uncertainty: {res_ooo_presess}")
        self.assertTrue(any("event-loop-stalls.ndjson: 1 stall(s)" in d for d in res_ooo_presess.details))

        # 10e. Negative: Unreadable rotated event-loop-stalls.ndjson.1 (open OSError) -> WARN!
        rot_stall = self._write_trace("event-loop-stalls.ndjson.1", [_stall_line(-200.0, 4000, 280)], mtime_offset_s=5.0)
        self._write_trace(
            "event-loop-stalls.ndjson",
            [_stall_line(-60.0, 4000, 290), _stall_line(30.241, 2349, 343)],
            mtime_offset_s=31.0,
        )
        os.chmod(rot_stall, 0o000)
        try:
            res_rot_unreadable = self._run_check_traces()
        finally:
            os.chmod(rot_stall, 0o644)
            rot_stall.unlink()
        self.assertEqual(res_rot_unreadable.status, "WARN", f"Unreadable rotated stall log must WARN: {res_rot_unreadable}")
        self.assertTrue(
            any("event-loop-stalls.ndjson: 1 unreadable/unparseable stall line(s)" in d for d in res_rot_unreadable.details),
            f"Unexpected details: {res_rot_unreadable.details}",
        )

        # 10f. Negative: Mid-read OSError on rotated .1 followed by a valid pre-session record + startup stall
        #      in the active file MUST NOT clear read_error_count -> WARN!
        class _FailingReader:
            def __iter__(self):
                raise OSError(errno.EIO, "simulated EIO on rotated stall file")

        active_payload = _stall_line(-60.0, 4000, 290) + "\n" + _stall_line(30.241, 2349, 343) + "\n"

        @contextlib.contextmanager
        def _fake_open_stalls(log_name: str, started_at: datetime):
            if log_name == "event-loop-stalls.ndjson":
                yield [
                    (self.logs_dir / "event-loop-stalls.ndjson.1", _FailingReader()),
                    (self.logs_dir / "event-loop-stalls.ndjson", io.StringIO(active_payload)),
                ]
            else:
                with real_open_traces(log_name, started_at) as handles:
                    yield handles

        real_open_traces = t3v._open_trace_files_for_session
        with mock.patch.object(t3v, "_open_trace_files_for_session", side_effect=_fake_open_stalls):
            res_mid_eio = self._run_check_traces()
        self.assertEqual(res_mid_eio.status, "WARN", f"Mid-read EIO must never be cleared by pre-session record: {res_mid_eio}")
        self.assertTrue(
            any("event-loop-stalls.ndjson: 1 stall(s)" in d for d in res_mid_eio.details),
            f"Unexpected details: {res_mid_eio.details}",
        )

        # 10g. Negative: os.fstat EIO on event-loop-stalls.ndjson MUST fail closed with WARN (never silently PASS)!
        stall_fstat_path = self._write_trace("event-loop-stalls.ndjson", [_stall_line(30.241, 2349, 343)], mtime_offset_s=31.0)
        real_fstat = os.fstat
        target_ino = stall_fstat_path.stat().st_ino

        def _fstat_eio_on_stall(fd: int):
            st = real_fstat(fd)
            if st.st_ino == target_ino:
                raise OSError(errno.EIO, "simulated fstat EIO on stall log")
            return st

        with mock.patch("os.fstat", side_effect=_fstat_eio_on_stall):
            res_fstat_eio = self._run_check_traces()
        self.assertEqual(res_fstat_eio.status, "WARN", f"fstat EIO on stall log must WARN, got {res_fstat_eio}")
        self.assertTrue(
            any("event-loop-stalls.ndjson: 1 unreadable/unparseable stall line(s)" in d for d in res_fstat_eio.details),
            f"Unexpected details: {res_fstat_eio.details}",
        )

        # 10h. Negative: Path.stat EIO during verify pass on event-loop-stalls.ndjson MUST fail closed with WARN!
        real_path_stat = Path.stat
        stall_stat_calls = 0

        def _stat_eio_on_verify(path_self: Path, *args: Any, **kwargs: Any):
            nonlocal stall_stat_calls
            if path_self.name == "event-loop-stalls.ndjson":
                stall_stat_calls += 1
                raise OSError(errno.EIO, "simulated verify stat EIO on stall log")
            return real_path_stat(path_self, *args, **kwargs)

        with mock.patch.object(Path, "stat", _stat_eio_on_verify):
            res_stat_eio = self._run_check_traces()
        self.assertGreaterEqual(stall_stat_calls, 1)
        self.assertEqual(res_stat_eio.status, "WARN", f"verify stat EIO on stall log must WARN, got {res_stat_eio}")
        self.assertTrue(
            any("event-loop-stalls.ndjson: 1 unreadable/unparseable stall line(s)" in d for d in res_stat_eio.details),
            f"Unexpected details: {res_stat_eio.details}",
        )

        # 10i & 10j. Negative: os.stat EIO during discovery in _trace_files_for_session on BOTH active
        #            event-loop-stalls.ndjson and rotated event-loop-stalls.ndjson.1 MUST propagate (never
        #            be swallowed by Python 3.14 Path.is_file()) and return WARN!
        rot_disc = self._write_trace("event-loop-stalls.ndjson.1", [_stall_line(10.0, 6000, 300)], mtime_offset_s=15.0)
        self._write_trace("event-loop-stalls.ndjson", [_stall_line(30.241, 2349, 343)], mtime_offset_s=31.0)
        real_os_stat = os.stat
        try:
            for target_name in ("event-loop-stalls.ndjson", "event-loop-stalls.ndjson.1"):
                disc_hits = 0

                def _os_stat_eio(path_arg: Any, *args: Any, _tname: str = target_name, **kwargs: Any):
                    nonlocal disc_hits
                    if Path(os.fspath(path_arg)).name == _tname:
                        disc_hits += 1
                        raise OSError(errno.EIO, f"simulated discovery os.stat EIO on {_tname}")
                    return real_os_stat(path_arg, *args, **kwargs)

                with mock.patch("os.stat", side_effect=_os_stat_eio):
                    res_disc_eio = self._run_check_traces()
                self.assertGreaterEqual(disc_hits, 1, f"Expected os.stat EIO to trigger on {target_name}")
                self.assertEqual(res_disc_eio.status, "WARN", f"Discovery os.stat EIO on {target_name} must WARN, got {res_disc_eio}")
                self.assertTrue(
                    any("event-loop-stalls.ndjson: 1 unreadable/unparseable stall line(s)" in d for d in res_disc_eio.details),
                    f"Unexpected details for {target_name}: {res_disc_eio.details}",
                )
        finally:
            rot_disc.unlink(missing_ok=True)


class TestCheckProviders(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.caches_dir = Path(self._tmp.name) / "caches"
        self.userdata_dir = Path(self._tmp.name) / "userdata"
        self.caches_dir.mkdir(parents=True)
        self.userdata_dir.mkdir(parents=True)
        self.started_at = datetime(2026, 12, 20, 0, 53, 43, tzinfo=timezone.utc)
        self.runtime = {
            "pid": 1614838,
            "startedAt": self.started_at.isoformat().replace("+00:00", "Z"),
            "serverVersion": "0.1.18-nightly.20261219.6491",
        }

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _iso_at(self, offset_s: float) -> str:
        return (self.started_at + timedelta(seconds=offset_s)).isoformat().replace("+00:00", "Z")

    def _write_caches(
        self,
        *,
        target_provider: str = "opencode",
        checked_offset_s: float = 42.2,
        reason: str = "probeFailed",
        msg: str = "OpenCode usage probe timed out",
    ) -> None:
        for prov in t3v.CORE_PROVIDERS:
            payload: dict[str, Any] = {
                "instanceId": prov,
                "driver": prov,
                "enabled": True,
                "installed": True,
                "models": [],
                "status": "ready",
                "auth": {"status": "authenticated"},
                "version": "1.0.0",
                "checkedAt": self._iso_at(15.0),
            }
            if prov in t3v.QUOTA_PROVIDERS:
                if prov == target_provider:
                    payload["usageLimits"] = {
                        "checkedAt": self._iso_at(checked_offset_s),
                        "unavailable": {"reason": reason, "message": msg},
                        "windows": [],
                    }
                else:
                    payload["usageLimits"] = {
                        "checkedAt": self._iso_at(15.0),
                        "windows": [{"id": "five_hour", "kind": "session", "label": "Session", "usedPercent": 10}],
                    }
            (self.caches_dir / f"{prov}.json").write_text(
                json.dumps(payload), encoding="utf-8"
            )

    def _run_check_providers(
        self,
        *,
        now_offset_s: float = 125.0,
        applied_patches: set[str] | None = None,
        runtime_env: dict[str, str] | None = None,
        server_alive: bool = True,
        runtime_override: dict[str, Any] | None = None,
        use_none_runtime: bool = False,
    ) -> Any:
        fake_now = self.started_at + timedelta(seconds=now_offset_s)

        class _FrozenDateTime(datetime):
            @classmethod
            def now(cls, tz: Any = None) -> datetime:
                return fake_now if tz is not None else fake_now.replace(tzinfo=None)

        rt = None if use_none_runtime else (self.runtime if runtime_override is None else runtime_override)
        with (
            mock.patch.object(t3v, "CACHES", self.caches_dir),
            mock.patch.object(t3v, "USERDATA", self.userdata_dir),
            mock.patch.object(t3v, "datetime", _FrozenDateTime),
            mock.patch.object(
                t3v, "read_runtime_probe_env", return_value=(runtime_env or {}, "server_proc")
            ),
            mock.patch.dict(os.environ, {}, clear=False),
        ):
            for key in t3v.PROVIDER_PROBE_ENV_KEYS.values():
                os.environ.pop(key, None)
            return t3v.check_providers(
                rt, server_alive=server_alive, applied_patches=applied_patches
            )

    def test_opencode_cold_usage_window_headroom_boundaries(self) -> None:
        # 1. Unpatched OpenCode with T3CODE_OPENCODE_PROBE_TIMEOUT_MS=60000:
        #    version_probe_timeout_s=60s + server_start_timeout_s=60s + probe_timeout_s=5s (unpatched) + 15s
        #    -> cold_usage_window_s = 140.0s (covers cold SATA boots: +42.2s, +70.6s, or 51s version probe + 36s start).
        for boot_offset in (42.2, 70.6, 107.0, 140.0):
            self._write_caches(target_provider="opencode", checked_offset_s=boot_offset)
            res_boot = self._run_check_providers(
                now_offset_s=180.0,
                applied_patches=set(),
                runtime_env={"T3CODE_OPENCODE_PROBE_TIMEOUT_MS": "60000"},
            )
            self.assertEqual(res_boot.status, "WARN", f"Expected cold-start WARN at +{boot_offset}s, got {res_boot}")
            self.assertTrue(
                any("opencode: cold-start usage probe timed out at boot" in d for d in res_boot.details)
            )

        # Outside unpatched 140s boot window (+140.5s) -> FAIL cleanly.
        self._write_caches(target_provider="opencode", checked_offset_s=140.5)
        res_past = self._run_check_providers(
            now_offset_s=180.0,
            applied_patches=set(),
            runtime_env={"T3CODE_OPENCODE_PROBE_TIMEOUT_MS": "60000"},
        )
        self.assertEqual(res_past.status, "FAIL", f"Expected FAIL past 140s window, got {res_past}")
        self.assertTrue(any("opencode: usageLimits unavailable (probeFailed:" in d for d in res_past.details))

        # Default (no env override): 10s version probe + 30s server start + 5s usage + 15s = 60.0s window.
        self._write_caches(target_provider="opencode", checked_offset_s=60.0)
        res_default_edge = self._run_check_providers(now_offset_s=125.0, applied_patches=set())
        self.assertEqual(res_default_edge.status, "WARN", f"Expected WARN at 60.0s default edge, got {res_default_edge}")

        self._write_caches(target_provider="opencode", checked_offset_s=60.5)
        res_default_fail = self._run_check_providers(now_offset_s=125.0, applied_patches=set())
        self.assertEqual(res_default_fail.status, "FAIL", f"Expected FAIL at 60.5s default edge, got {res_default_fail}")

        # Unknown patch state (applied_patches=None) with T3CODE_OPENCODE_PROBE_TIMEOUT_MS=60000
        # MUST fail closed to the unpatched 140s window (not widen to patched 155s): +140s WARN, +140.5s FAIL.
        self._write_caches(target_provider="opencode", checked_offset_s=140.0)
        res_unknown_edge = self._run_check_providers(
            now_offset_s=180.0,
            applied_patches=None,
            runtime_env={"T3CODE_OPENCODE_PROBE_TIMEOUT_MS": "60000"},
        )
        self.assertEqual(res_unknown_edge.status, "WARN", f"Expected WARN at +140s when applied_patches=None, got {res_unknown_edge}")

        self._write_caches(target_provider="opencode", checked_offset_s=140.5)
        res_unknown_fail = self._run_check_providers(
            now_offset_s=180.0,
            applied_patches=None,
            runtime_env={"T3CODE_OPENCODE_PROBE_TIMEOUT_MS": "60000"},
        )
        self.assertEqual(res_unknown_fail.status, "FAIL", f"Expected FAIL at +140.5s when applied_patches=None, got {res_unknown_fail}")

        # Negative -5s lower bound: -5.0s inclusive -> WARN; -5.5s (stale pre-boot) -> FAIL.
        self._write_caches(target_provider="opencode", checked_offset_s=-5.0)
        res_neg_edge = self._run_check_providers(now_offset_s=125.0, applied_patches=set())
        self.assertEqual(res_neg_edge.status, "WARN", f"Expected WARN at exact -5.0s lower bound, got {res_neg_edge}")

        self._write_caches(target_provider="opencode", checked_offset_s=-5.5)
        res_neg_fail = self._run_check_providers(now_offset_s=125.0, applied_patches=set())
        self.assertEqual(res_neg_fail.status, "FAIL", f"Expected FAIL below -5s lower bound, got {res_neg_fail}")

        # Antigravity also fails closed when applied_patches=None (unpatched window 2*30+60=120s vs patched 2*60+60=180s).
        self._write_caches(target_provider="antigravity", checked_offset_s=130.0)
        res_agy_unknown_fail = self._run_check_providers(
            now_offset_s=180.0,
            applied_patches=None,
            runtime_env={"T3CODE_ANTIGRAVITY_PROBE_TIMEOUT_MS": "60000"},
        )
        self.assertEqual(res_agy_unknown_fail.status, "FAIL", f"Expected antigravity FAIL at +130s when applied_patches=None, got {res_agy_unknown_fail}")

        res_agy_patched_warn = self._run_check_providers(
            now_offset_s=180.0,
            applied_patches={"pr-50251"},
            runtime_env={"T3CODE_ANTIGRAVITY_PROBE_TIMEOUT_MS": "60000"},
        )
        self.assertEqual(res_agy_patched_warn.status, "WARN", f"Expected antigravity WARN at +130s when pr-50251 applied, got {res_agy_patched_warn}")

        # Past recovery grace (uptime_s >= 360s) even with checkedAt=+42.2s -> FAIL cleanly.
        self._write_caches(target_provider="opencode", checked_offset_s=42.2)
        res_grace = self._run_check_providers(now_offset_s=400.0, applied_patches=set())
        self.assertEqual(res_grace.status, "FAIL", f"Expected FAIL past recovery grace, got {res_grace}")

        # Non-probeFailed reason inside window (both valid-schema "unsupported" and invalid "unauthorized") -> FAIL cleanly.
        for bad_reason in ("unsupported", "unauthorized"):
            self._write_caches(target_provider="opencode", checked_offset_s=42.2, reason=bad_reason)
            res_auth = self._run_check_providers(now_offset_s=125.0, applied_patches=set())
            self.assertEqual(res_auth.status, "FAIL", f"Expected FAIL for reason={bad_reason!r}, got {res_auth}")

        # 2. Patched OpenCode with T3CODE_OPENCODE_PROBE_TIMEOUT_MS=60000 ->
        #    usage capped at SERVER_USAGE_LIMITS_MAX_TIMEOUT_MS=20s -> window = 60 + 60 + 20 + 15 = 155.0s
        #    for both local-opencode-cold-start and legacy local-cold-start-probes patch IDs.
        for patch_id in ("local-opencode-cold-start", "local-cold-start-probes"):
            self._write_caches(target_provider="opencode", checked_offset_s=155.0)
            res_patched_ok = self._run_check_providers(
                now_offset_s=180.0,
                applied_patches={patch_id},
                runtime_env={"T3CODE_OPENCODE_PROBE_TIMEOUT_MS": "60000"},
            )
            self.assertEqual(res_patched_ok.status, "WARN", f"Expected WARN at +155s patched ({patch_id}), got {res_patched_ok}")

            self._write_caches(target_provider="opencode", checked_offset_s=155.5)
            res_patched_fail = self._run_check_providers(
                now_offset_s=180.0,
                applied_patches={patch_id},
                runtime_env={"T3CODE_OPENCODE_PROBE_TIMEOUT_MS": "60000"},
            )
            self.assertEqual(res_patched_fail.status, "FAIL", f"Expected FAIL at +155.5s patched ({patch_id}), got {res_patched_fail}")

        # 3. Non-OpenCode quota provider (codex) uses CODEX_AUTH_PROBE_TIMEOUT_MS=20s (+20s = 40s window, not widened to 60s).
        for ok_off in (35.0, 40.0):
            self._write_caches(target_provider="codex", checked_offset_s=ok_off)
            res_codex_warn = self._run_check_providers(now_offset_s=125.0, applied_patches=set())
            self.assertEqual(res_codex_warn.status, "WARN", f"Expected codex WARN at +{ok_off}s, got {res_codex_warn}")

        for fail_off in (40.5, 42.2):
            self._write_caches(target_provider="codex", checked_offset_s=fail_off)
            res_codex_fail = self._run_check_providers(now_offset_s=125.0, applied_patches=set())
            self.assertEqual(res_codex_fail.status, "FAIL", f"Expected codex FAIL at +{fail_off}s, got {res_codex_fail}")

    def test_claude_agent_warning_cold_start_timeout_degrades_to_warn_and_fails_closed(self) -> None:
        claude_env = {"T3CODE_CLAUDE_PROBE_TIMEOUT_MS": "60000"}

        def _set_provider_probe(
            provider: str = "claudeAgent",
            *,
            p_status: str = "warning",
            auth_status: str = "unknown",
            msg: str = "Timed out after 60s while checking Claude account status.",
            checked_offset_s: float = 60.0,
        ) -> None:
            self._write_caches(target_provider="")
            payload = {
                "instanceId": provider,
                "driver": provider,
                "enabled": True,
                "installed": True,
                "models": [],
                "status": p_status,
                "auth": {"status": auth_status},
                "version": "2.1.354",
                "message": msg,
                "checkedAt": self._iso_at(checked_offset_s),
            }
            (self.caches_dir / f"{provider}.json").write_text(json.dumps(payload), encoding="utf-8")

        # 1. Positive: claudeAgent status="warning" + auth="unknown" cold-start timeout within 60+20=80s -> WARN.
        for offset in (60.0, 80.0):
            _set_provider_probe(checked_offset_s=offset)
            res = self._run_check_providers(now_offset_s=125.0, applied_patches=set(), runtime_env=claude_env)
            self.assertEqual(res.status, "WARN", f"Expected WARN at +{offset}s, got {res}")
            self.assertTrue(
                any("claudeAgent: cold-start health probe timed out at boot" in d for d in res.details),
                f"Unexpected details: {res.details}",
            )

        # 2. Negative: status="warning" with non-timeout message -> FAIL.
        _set_provider_probe(msg="Claude CLI is not authenticated.", checked_offset_s=20.0)
        res_non_to = self._run_check_providers(now_offset_s=125.0, applied_patches=set(), runtime_env=claude_env)
        self.assertEqual(res_non_to.status, "FAIL", f"Expected FAIL for non-timeout warning, got {res_non_to}")

        # 3. Negative: status="warning" timeout PAST cold_health_window_s (+80.5s) -> FAIL.
        _set_provider_probe(checked_offset_s=80.5)
        res_past_win = self._run_check_providers(now_offset_s=125.0, applied_patches=set(), runtime_env=claude_env)
        self.assertEqual(res_past_win.status, "FAIL", f"Expected FAIL past cold health window, got {res_past_win}")

        # 4. Negative: status="warning" timeout PAST recovery grace (uptime 400s >= 360s) -> FAIL.
        _set_provider_probe(checked_offset_s=60.0)
        res_past_grace = self._run_check_providers(now_offset_s=400.0, applied_patches=set(), runtime_env=claude_env)
        self.assertEqual(res_past_grace.status, "FAIL", f"Expected FAIL past recovery grace, got {res_past_grace}")

        # 5. Negative: claudeAgent status="warning" with auth != "unknown" (e.g. "unauthenticated"),
        #    status="disabled", or status="ready"/auth="unauthenticated" -> FAIL.
        for bad_status, bad_auth in (
            ("warning", "unauthenticated"),
            ("warning", "authenticated"),
            ("disabled", "unknown"),
            ("ready", "unauthenticated"),
        ):
            _set_provider_probe(p_status=bad_status, auth_status=bad_auth, checked_offset_s=20.0)
            res_bad = self._run_check_providers(now_offset_s=125.0, applied_patches=set(), runtime_env=claude_env)
            self.assertEqual(res_bad.status, "FAIL", f"Expected FAIL for claudeAgent {bad_status}/{bad_auth}, got {res_bad}")

        # 6. Negative: Non-claudeAgent providers with status="warning" + auth="unknown" + timeout msg -> FAIL.
        for other_prov in ("antigravity", "opencode", "codex", "pi"):
            _set_provider_probe(
                provider=other_prov,
                p_status="warning",
                auth_status="unknown",
                msg="Timed out after 30s while checking status.",
                checked_offset_s=20.0,
            )
            res_other = self._run_check_providers(now_offset_s=125.0, applied_patches=set())
            self.assertEqual(res_other.status, "FAIL", f"Expected FAIL for {other_prov} warning timeout, got {res_other}")

    def test_codex_cold_start_model_catalog_warning_degrades_to_warn_and_fails_closed(self) -> None:
        codex_msg = "Codex did not return its model catalog in time."
        codex_env_60s = {"T3CODE_CODEX_PROBE_TIMEOUT_MS": "60000"}

        def _set_probe(
            provider: str = "codex",
            *,
            p_status: str = "warning",
            auth_status: str | None = "authenticated",
            msg: str | None = codex_msg,
            checked_at: Any = "DEFAULT",
            checked_offset_s: float = 58.0,
        ) -> None:
            self._write_caches(target_provider="")
            payload: dict[str, Any] = {
                "instanceId": provider,
                "driver": provider,
                "enabled": True,
                "installed": True,
                "models": [],
                "status": p_status,
                "auth": {"status": auth_status} if auth_status is not None else {},
                "version": "0.160.0",
            }
            if msg is not None:
                payload["message"] = msg
            if checked_at == "DEFAULT":
                payload["checkedAt"] = self._iso_at(checked_offset_s)
            elif checked_at is not None:
                payload["checkedAt"] = checked_at
            (self.caches_dir / f"{provider}.json").write_text(json.dumps(payload), encoding="utf-8")

        # 1. Positive: codex status="warning" + auth="authenticated" + catalog-timeout message
        #    within configured 60s + 20s = 80s window and within 360s grace -> WARN (4/5 ready).
        for offset in (-5.0, 10.0, 58.0, 80.0):
            _set_probe(checked_offset_s=offset)
            res = self._run_check_providers(now_offset_s=114.0, applied_patches=set(), runtime_env=codex_env_60s)
            self.assertEqual(res.status, "WARN", f"Expected WARN at +{offset}s, got {res}")
            self.assertTrue(res.summary.startswith("4/5 ready; codex: cold-start health probe timed out at boot"))
            self.assertTrue(
                any(
                    "codex: cold-start health probe timed out at boot (Codex did not return its model catalog in time.); auto-retries on ~5m refresh"
                    in d
                    for d in res.details
                ),
                f"Unexpected details: {res.details}",
            )

        # Also accept without trailing period; verify exact grace boundary (359.9s WARN vs 360.0s FAIL).
        _set_probe(msg="Codex did not return its model catalog in time", checked_offset_s=58.0)
        res_noperiod = self._run_check_providers(now_offset_s=359.9, applied_patches=set(), runtime_env=codex_env_60s)
        self.assertEqual(res_noperiod.status, "WARN", f"Expected WARN at 359.9s grace, got {res_noperiod}")

        _set_probe(checked_offset_s=58.0)
        res_at_grace = self._run_check_providers(now_offset_s=360.0, applied_patches=set(), runtime_env=codex_env_60s)
        self.assertEqual(res_at_grace.status, "FAIL", f"Expected FAIL at exact 360.0s grace boundary, got {res_at_grace}")

        # 2. Default Codex window reflects CODEX_AUTH_PROBE_TIMEOUT_MS = 20_000 (+20s headroom = 40.0s),
        #    honors intermediate overrides (25_000 -> 45.0s), and ignores >int32 overflow (back to 40.0s).
        for env_map, ok_edge, fail_edge in (
            ({}, 40.0, 40.5),
            ({"T3CODE_CODEX_PROBE_TIMEOUT_MS": "25000"}, 45.0, 45.5),
            (codex_env_60s, 80.0, 80.5),
            ({"T3CODE_CODEX_PROBE_TIMEOUT_MS": "2147483648"}, 40.0, 40.5),
        ):
            _set_probe(checked_offset_s=ok_edge)
            res_ok = self._run_check_providers(now_offset_s=125.0, applied_patches=set(), runtime_env=env_map)
            self.assertEqual(res_ok.status, "WARN", f"Expected WARN at +{ok_edge}s for env={env_map}, got {res_ok}")

            _set_probe(checked_offset_s=fail_edge)
            res_fail = self._run_check_providers(now_offset_s=125.0, applied_patches=set(), runtime_env=env_map)
            self.assertEqual(res_fail.status, "FAIL", f"Expected FAIL at +{fail_edge}s for env={env_map}, got {res_fail}")

        # 3. Negative: below -5s lower bound -> FAIL.
        _set_probe(checked_offset_s=-5.1)
        res_pre = self._run_check_providers(now_offset_s=125.0, applied_patches=set(), runtime_env=codex_env_60s)
        self.assertEqual(res_pre.status, "FAIL", f"Expected FAIL at -5.1s, got {res_pre}")

        # 4. Negative: missing / malformed checkedAt or missing runtime/startedAt -> FAIL.
        for bad_checked in (None, "", "not-a-timestamp", 12345, True):
            _set_probe(checked_at=bad_checked)
            res_bad_ts = self._run_check_providers(now_offset_s=125.0, applied_patches=set(), runtime_env=codex_env_60s)
            self.assertEqual(res_bad_ts.status, "FAIL", f"Expected FAIL for checkedAt={bad_checked!r}, got {res_bad_ts}")

        _set_probe(checked_offset_s=20.0)
        res_no_rt = self._run_check_providers(now_offset_s=125.0, applied_patches=set(), runtime_env=codex_env_60s, use_none_runtime=True)
        self.assertEqual(res_no_rt.status, "FAIL", f"Expected FAIL when runtime is None, got {res_no_rt}")

        res_bad_start = self._run_check_providers(
            now_offset_s=125.0,
            applied_patches=set(),
            runtime_env=codex_env_60s,
            runtime_override={"pid": 1, "startedAt": "bad-ts"},
        )
        self.assertEqual(res_bad_start.status, "FAIL", f"Expected FAIL when startedAt is invalid, got {res_bad_start}")

        # 5. Negative: unrelated or spoofed warning messages -> FAIL.
        for bad_msg in (
            "",
            "Timed out after 60s while checking Codex.",
            "Codex did not respond in time.",
            "Codex did not answer the config request.",
            "Codex CLI is not signed in.",
            "Prefix: Codex did not return its model catalog in time.",
            "Codex did not return its model catalog in time. Also failed auth.",
            "Codex did not return its model catalog in time...",
        ):
            _set_probe(msg=bad_msg, checked_offset_s=20.0)
            res_msg = self._run_check_providers(now_offset_s=125.0, applied_patches=set(), runtime_env=codex_env_60s)
            self.assertEqual(res_msg.status, "FAIL", f"Expected FAIL for msg={bad_msg!r}, got {res_msg}")

        # 6. Negative: non-authenticated Codex auth states and wrong provider statuses -> FAIL.
        for bad_status, bad_auth in (
            ("warning", "unknown"),
            ("warning", "unauthenticated"),
            ("warning", None),
            ("error", "authenticated"),
            ("disabled", "authenticated"),
            ("ready", "unauthenticated"),
        ):
            _set_probe(p_status=bad_status, auth_status=bad_auth, checked_offset_s=20.0)
            res_state = self._run_check_providers(now_offset_s=125.0, applied_patches=set(), runtime_env=codex_env_60s)
            self.assertEqual(
                res_state.status,
                "FAIL",
                f"Expected FAIL for codex {bad_status}/{bad_auth}, got {res_state}",
            )

        # 7. Negative: non-codex providers with identical status/auth/message -> FAIL.
        for other_prov in ("antigravity", "opencode", "claudeAgent", "pi"):
            _set_probe(provider=other_prov, checked_offset_s=20.0)
            res_other = self._run_check_providers(now_offset_s=125.0, applied_patches=set(), runtime_env=codex_env_60s)
            self.assertEqual(res_other.status, "FAIL", f"Expected FAIL for non-codex {other_prov}, got {res_other}")

        # 8. Preserves server_alive=False WARN behavior (even past grace or with non-matching message).
        _set_probe(msg=codex_msg, checked_offset_s=58.0)
        res_stopped = self._run_check_providers(
            now_offset_s=500.0,
            applied_patches=set(),
            runtime_env=codex_env_60s,
            server_alive=False,
        )
        self.assertEqual(res_stopped.status, "WARN", f"Expected WARN when server_alive=False, got {res_stopped}")
        self.assertIn("cached from stopped session", res_stopped.summary)

        # 9. Codex cold-start catalog warning MUST still validate usageLimits (CodexProvider.ts:818-835,1345-1395):
        def _set_codex_with_ul(usage_limits: Any, *, checked_offset_s: float = 58.0) -> None:
            self._write_caches(target_provider="")
            (self.caches_dir / "codex.json").write_text(
                json.dumps({
                    "instanceId": "codex",
                    "driver": "codex",
                    "enabled": True,
                    "installed": True,
                    "models": [],
                    "status": "warning",
                    "auth": {"status": "authenticated"},
                    "version": "0.160.0",
                    "message": codex_msg,
                    "checkedAt": self._iso_at(checked_offset_s),
                    "usageLimits": usage_limits,
                }),
                encoding="utf-8",
            )

        # (a) Valid in-window cold-start "unsupported" (shared config/read timeout) or "probeFailed" -> WARN.
        for ul_reason in ("unsupported", "probeFailed"):
            _set_codex_with_ul({
                "checkedAt": self._iso_at(58.0),
                "windows": [],
                "unavailable": {"reason": ul_reason},
            })
            res_ul_ok = self._run_check_providers(
                now_offset_s=114.0, applied_patches=set(), runtime_env=codex_env_60s
            )
            self.assertEqual(res_ul_ok.status, "WARN", f"Expected WARN for in-window {ul_reason}, got {res_ul_ok}")

        # (b) Malformed usageLimits -> FAIL (summary surfaces FAIL ahead of catalog WARN).
        for bad_ul in ("bad", ["list"], 123, True):
            _set_codex_with_ul(bad_ul)
            res_ul_mal = self._run_check_providers(
                now_offset_s=114.0, applied_patches=set(), runtime_env=codex_env_60s
            )
            self.assertEqual(res_ul_mal.status, "FAIL", f"Expected FAIL for usageLimits={bad_ul!r}, got {res_ul_mal}")
            self.assertIn("codex: malformed usageLimits", res_ul_mal.summary)

        # (c) Future ul_ts (> now + 5s) -> FAIL even for probeFailed / unsupported.
        for ul_reason in ("unsupported", "probeFailed"):
            _set_codex_with_ul(
                {
                    "checkedAt": self._iso_at(15.1),
                    "windows": [],
                    "unavailable": {"reason": ul_reason},
                },
                checked_offset_s=10.0,
            )
            res_ul_fut = self._run_check_providers(
                now_offset_s=10.0, applied_patches=set(), runtime_env=codex_env_60s
            )
            self.assertEqual(res_ul_fut.status, "FAIL", f"Expected FAIL for future ul_ts ({ul_reason}), got {res_ul_fut}")

        # (d) Missing/non-string checkedAt on "unavailable" -> malformed FAIL; stale/out-of-window/bad-ts/disallowed -> FAIL.
        _set_codex_with_ul({"windows": [], "unavailable": {"reason": "unsupported"}})
        res_ul_missing_ts = self._run_check_providers(
            now_offset_s=114.0, applied_patches=set(), runtime_env=codex_env_60s
        )
        self.assertEqual(res_ul_missing_ts.status, "FAIL")
        self.assertIn("codex: malformed usageLimits", res_ul_missing_ts.summary)

        for bad_ul_obj in (
            {"checkedAt": self._iso_at(-5.1), "windows": [], "unavailable": {"reason": "unsupported"}},
            {"checkedAt": self._iso_at(80.5), "windows": [], "unavailable": {"reason": "unsupported"}},
            {"checkedAt": "bad-ts", "windows": [], "unavailable": {"reason": "unsupported"}},
            {"checkedAt": self._iso_at(58.0), "windows": [], "unavailable": {"reason": "unauthorized"}},
            {"checkedAt": self._iso_at(58.0), "windows": [], "unavailable": True},
        ):
            _set_codex_with_ul(bad_ul_obj)
            res_ul_bad = self._run_check_providers(
                now_offset_s=114.0, applied_patches=set(), runtime_env=codex_env_60s
            )
            self.assertEqual(res_ul_bad.status, "FAIL", f"Expected FAIL for ul={bad_ul_obj!r}, got {res_ul_bad}")
            self.assertIn("codex: usageLimits unavailable", res_ul_bad.summary)

    def test_check_providers_fail_first_summary_and_details_priority(self) -> None:
        # 1. WARN provider (opencode) precedes FAIL provider (codex) in CORE_PROVIDERS, plus advisories:
        #    summary and details[0] MUST surface the FAIL detail, not opencode's WARN or advisories.
        self._write_caches(
            target_provider="opencode",
            checked_offset_s=42.2,
            reason="probeFailed",
            msg="OpenCode workspace usage request timed out.",
        )
        ag_path = self.caches_dir / "antigravity.json"
        ag_data = json.loads(ag_path.read_text(encoding="utf-8"))
        ag_data["versionAdvisory"] = {"status": "behind_latest", "latestVersion": "9.9.9"}
        ag_path.write_text(json.dumps(ag_data), encoding="utf-8")

        codex_path = self.caches_dir / "codex.json"
        codex_path.write_text(
            json.dumps(
                {
                    "instanceId": "codex",
                    "driver": "codex",
                    "enabled": True,
                    "installed": True,
                    "models": [],
                    "status": "error",
                    "auth": {"status": "unauthenticated"},
                    "version": "0.160.0",
                    "message": "Codex CLI is not signed in.",
                    "checkedAt": self._iso_at(20.0),
                    "versionAdvisory": {"status": "behind_latest", "latestVersion": "0.161.0"},
                }
            ),
            encoding="utf-8",
        )
        res_fail = self._run_check_providers(
            now_offset_s=114.0,
            applied_patches={"local-opencode-cold-start"},
            runtime_env={"T3CODE_OPENCODE_PROBE_TIMEOUT_MS": "60000"},
        )
        self.assertEqual(res_fail.status, "FAIL")
        self.assertEqual(
            res_fail.summary,
            "4/5 ready; codex: status=error, auth=unauthenticated Codex CLI is not signed in.",
        )
        self.assertEqual(len(res_fail.details), 3)
        self.assertTrue(res_fail.details[0].startswith("codex: status=error"))
        self.assertTrue(res_fail.details[1].startswith("opencode: cold-start usage probe timed out at boot"))
        self.assertTrue(res_fail.details[2].startswith("Updates available: "))

        # 2. Exact 04:08 EST cold-boot scenario: opencode cold usage WARN + codex cold catalog WARN ->
        #    overall WARN (not FAIL), summary shows first WARN, advisories stay last.
        codex_path.write_text(
            json.dumps(
                {
                    "instanceId": "codex",
                    "driver": "codex",
                    "enabled": True,
                    "installed": True,
                    "models": [],
                    "status": "warning",
                    "auth": {"status": "authenticated"},
                    "version": "0.160.0",
                    "message": "Codex did not return its model catalog in time.",
                    "checkedAt": self._iso_at(58.0),
                }
            ),
            encoding="utf-8",
        )
        res_both_warn = self._run_check_providers(
            now_offset_s=114.0,
            applied_patches={"local-opencode-cold-start"},
            runtime_env={
                "T3CODE_OPENCODE_PROBE_TIMEOUT_MS": "60000",
                "T3CODE_CODEX_PROBE_TIMEOUT_MS": "60000",
            },
        )
        self.assertEqual(res_both_warn.status, "WARN", f"Expected WARN when both are cold-start, got {res_both_warn}")
        self.assertTrue(
            res_both_warn.summary.startswith("4/5 ready; opencode: cold-start usage probe timed out at boot")
        )
        self.assertTrue(res_both_warn.details[0].startswith("opencode: cold-start usage probe timed out at boot"))
        self.assertTrue(res_both_warn.details[1].startswith("codex: cold-start health probe timed out at boot"))
        self.assertTrue(res_both_warn.details[2].startswith("Updates available: "))

        # 3. Multiple WARNs (antigravity 0-windows + opencode cold-start) before multiple FAILs
        #    (claudeAgent malformed usageLimits + codex missing cache): FAILs precede WARNs in
        #    CORE_PROVIDERS order, summary shows first FAIL, advisories stay last.
        ag_data = json.loads(ag_path.read_text(encoding="utf-8"))
        ag_data["usageLimits"] = {"checkedAt": self._iso_at(15.0), "windows": []}
        ag_path.write_text(json.dumps(ag_data), encoding="utf-8")
        claude_path = self.caches_dir / "claudeAgent.json"
        claude_data = json.loads(claude_path.read_text(encoding="utf-8"))
        claude_data["usageLimits"] = "not-a-dict"
        claude_path.write_text(json.dumps(claude_data), encoding="utf-8")
        codex_path.unlink()  # Missing cache FAIL after claudeAgent FAIL
        res_multi = self._run_check_providers(
            now_offset_s=114.0,
            applied_patches={"local-opencode-cold-start"},
            runtime_env={"T3CODE_OPENCODE_PROBE_TIMEOUT_MS": "60000"},
        )
        self.assertEqual(res_multi.status, "FAIL")
        self.assertTrue(res_multi.summary.startswith("4/5 ready; claudeAgent: malformed usageLimits"))
        self.assertEqual(len(res_multi.details), 5)
        self.assertTrue(res_multi.details[0].startswith("claudeAgent: malformed usageLimits"))
        self.assertTrue(res_multi.details[1].startswith("codex: cache file missing"))
        self.assertTrue(res_multi.details[2].startswith("antigravity: usageLimits has 0 windows"))
        self.assertTrue(res_multi.details[3].startswith("opencode: cold-start usage probe timed out at boot"))
        self.assertTrue(res_multi.details[4].startswith("Updates available: "))

        # 4. PASS with advisories ("behind_latest") stays PASS; "current"/"unknown" emit NO advisory.
        self._write_caches(target_provider="")
        ag_data = json.loads(ag_path.read_text(encoding="utf-8"))
        ag_data["versionAdvisory"] = {"status": "behind_latest", "latestVersion": "9.9.9"}
        ag_path.write_text(json.dumps(ag_data), encoding="utf-8")
        cl_p = self.caches_dir / "claudeAgent.json"
        cl_d = json.loads(cl_p.read_text(encoding="utf-8"))
        cl_d["versionAdvisory"] = {"status": "current"}
        cl_p.write_text(json.dumps(cl_d), encoding="utf-8")
        cx_p = self.caches_dir / "codex.json"
        cx_d = json.loads(cx_p.read_text(encoding="utf-8"))
        cx_d["versionAdvisory"] = {"status": "unknown"}
        cx_p.write_text(json.dumps(cx_d), encoding="utf-8")
        res_pass_adv = self._run_check_providers(now_offset_s=114.0, applied_patches=set())
        self.assertEqual(res_pass_adv.status, "PASS")
        self.assertEqual(res_pass_adv.summary, "5/5 providers ready & authenticated")
        self.assertEqual(res_pass_adv.details, ["Updates available: antigravity 1.0.0 -> 9.9.9"])

        # 5. Stopped server with all ready + advisory -> WARN summary reports stopped server, not advisory.
        res_stop_adv = self._run_check_providers(now_offset_s=114.0, applied_patches=set(), server_alive=False)
        self.assertEqual(res_stop_adv.status, "WARN")
        self.assertTrue(res_stop_adv.summary.startswith("5/5 ready; T3 Code is not running"))
        self.assertTrue(res_stop_adv.details[0].startswith("T3 Code is not running"))
        self.assertEqual(res_stop_adv.details[1], "Updates available: antigravity 1.0.0 -> 9.9.9")

        # 6. Earlier FAIL followed by later ready checkedAt WARN and needsUsageAccess WARN -> stays FAIL with FAIL first!
        self._write_caches(target_provider="")
        ag_d = json.loads(ag_path.read_text(encoding="utf-8"))
        ag_d["usageLimits"] = None  # FAIL on antigravity
        ag_path.write_text(json.dumps(ag_d), encoding="utf-8")
        oc_p = self.caches_dir / "opencode.json"
        oc_d = json.loads(oc_p.read_text(encoding="utf-8"))
        oc_d["checkedAt"] = self._iso_at(-100.0)  # stale ready checkedAt WARN
        oc_d["usageLimits"] = {"checkedAt": self._iso_at(15.0), "windows": [], "needsUsageAccess": True}
        oc_p.write_text(json.dumps(oc_d), encoding="utf-8")
        res_f_then_w = self._run_check_providers(now_offset_s=125.0, applied_patches=set())
        self.assertEqual(res_f_then_w.status, "FAIL")
        self.assertTrue(res_f_then_w.summary.startswith("5/5 ready; antigravity: malformed usageLimits"))
        self.assertTrue(res_f_then_w.details[0].startswith("antigravity: malformed usageLimits"))
        self.assertTrue(any("opencode: stale cache checkedAt" in d for d in res_f_then_w.details))
        self.assertTrue(any("opencode: usageLimits requires usage access grant" in d for d in res_f_then_w.details))

    def test_future_checked_at_bounds_and_provider_timeout_defaults(self) -> None:
        # 1. Far-future health checkedAt (> now_utc + 5s) MUST FAIL even inside cold_health_window_s.
        for offset, expected in ((15.0, "WARN"), (15.1, "FAIL")):
            self._write_caches(target_provider="")
            (self.caches_dir / "codex.json").write_text(
                json.dumps({
                    "instanceId": "codex",
                    "driver": "codex",
                    "enabled": True,
                    "installed": True,
                    "models": [],
                    "status": "warning",
                    "auth": {"status": "authenticated"},
                    "version": "0.160.0",
                    "message": "Codex did not return its model catalog in time.",
                    "checkedAt": self._iso_at(offset),
                }),
                encoding="utf-8",
            )
            res = self._run_check_providers(
                now_offset_s=10.0,
                applied_patches=set(),
                runtime_env={"T3CODE_CODEX_PROBE_TIMEOUT_MS": "60000"},
            )
            self.assertEqual(res.status, expected, f"Health checkedAt +{offset}s vs now +10s -> {res}")

        # 2. Far-future usageLimits.checkedAt (> now_utc + 5s) MUST FAIL even inside cold_usage_window_s.
        for offset, expected in ((15.0, "WARN"), (15.1, "FAIL")):
            self._write_caches(target_provider="opencode", checked_offset_s=offset)
            res = self._run_check_providers(
                now_offset_s=10.0,
                applied_patches=set(),
                runtime_env={"T3CODE_OPENCODE_PROBE_TIMEOUT_MS": "60000"},
            )
            self.assertEqual(res.status, expected, f"Usage checkedAt +{offset}s vs now +10s -> {res}")

        # 3. Aligned upstream provider health defaults:
        #    claudeAgent = 25s (+20s = 45s default; 30000ms -> 50s);
        #    antigravity = 90s (+20s = 110s default; 120000ms -> 140s).
        for prov, p_status, auth_status, msg, env_map, ok_edge, fail_edge in (
            ("claudeAgent", "warning", "unknown", "Timed out after 25s while checking Claude account status.", {}, 45.0, 45.5),
            ("claudeAgent", "warning", "unknown", "Timed out after 30s while checking Claude account status.", {"T3CODE_CLAUDE_PROBE_TIMEOUT_MS": "30000"}, 50.0, 50.5),
            ("antigravity", "error", "unknown", "Antigravity did not respond to its local health check within 90 seconds.", {}, 110.0, 110.5),
            ("antigravity", "error", "unknown", "Antigravity did not respond to its local health check within 120 seconds.", {"T3CODE_ANTIGRAVITY_PROBE_TIMEOUT_MS": "120000"}, 140.0, 140.5),
        ):
            for offset, expected in ((ok_edge, "WARN"), (fail_edge, "FAIL")):
                self._write_caches(target_provider="")
                (self.caches_dir / f"{prov}.json").write_text(
                    json.dumps({
                        "instanceId": prov,
                        "driver": prov,
                        "enabled": True,
                        "installed": True,
                        "models": [],
                        "status": p_status,
                        "auth": {"status": auth_status},
                        "version": "1.0.0",
                        "message": msg,
                        "checkedAt": self._iso_at(offset),
                    }),
                    encoding="utf-8",
                )
                res = self._run_check_providers(now_offset_s=200.0, applied_patches=set(), runtime_env=env_map)
                self.assertEqual(res.status, expected, f"{prov} env={env_map} +{offset}s -> {res}")

        # 4. Aligned Claude usage probe window (ClaudeProvider.ts:632,652: 25s capabilities + 4s usage + 20s = 49s;
        #    <= 25s override ignored -> 49s; 30s -> 54s; 60s -> 84s).
        for env_map, ok_edge, fail_edge in (
            ({}, 49.0, 49.5),
            ({"T3CODE_CLAUDE_PROBE_TIMEOUT_MS": "20000"}, 49.0, 49.5),
            ({"T3CODE_CLAUDE_PROBE_TIMEOUT_MS": "30000"}, 54.0, 54.5),
            ({"T3CODE_CLAUDE_PROBE_TIMEOUT_MS": "60000"}, 84.0, 84.5),
        ):
            for offset, expected in ((ok_edge, "WARN"), (fail_edge, "FAIL")):
                self._write_caches(target_provider="claudeAgent", checked_offset_s=offset)
                res = self._run_check_providers(now_offset_s=200.0, applied_patches=set(), runtime_env=env_map)
                self.assertEqual(res.status, expected, f"claudeAgent usage env={env_map} +{offset}s -> {res}")

        # 5. Pi cold-start ready/unknown discovery fallback messages (packages/provider-pi/src/server/status.ts:603-644)
        #    + pr-50250 "~30s" retry copy ONLY on status=="error" health timeouts.
        for pi_msg in sorted(t3v.PI_COLD_DISCOVERY_MESSAGES):
            for env_map, ok_edge, fail_edge in (
                ({}, 50.0, 50.5),
                ({"T3CODE_PI_PROBE_TIMEOUT_MS": "60000"}, 80.0, 80.5),
            ):
                self._write_caches(target_provider="")
                (self.caches_dir / "pi.json").write_text(
                    json.dumps({
                        "instanceId": "pi",
                        "driver": "pi",
                        "enabled": True,
                        "installed": True,
                        "models": [],
                        "status": "ready",
                        "auth": {"status": "unknown"},
                        "version": "1.0.0",
                        "message": pi_msg,
                        "checkedAt": self._iso_at(ok_edge),
                    }),
                    encoding="utf-8",
                )
                res_pi_ok = self._run_check_providers(
                    now_offset_s=200.0, applied_patches={"pr-50250"}, runtime_env=env_map
                )
                self.assertEqual(res_pi_ok.status, "WARN", f"Expected Pi cold WARN at +{ok_edge}s: {res_pi_ok}")
                self.assertTrue(
                    any("auto-retries on ~5m refresh" in d for d in res_pi_ok.details),
                    f"Pi ready/unknown should keep ~5m copy even with pr-50250: {res_pi_ok.details}",
                )

                (self.caches_dir / "pi.json").write_text(
                    json.dumps({
                        "instanceId": "pi",
                        "driver": "pi",
                        "enabled": True,
                        "installed": True,
                        "models": [],
                        "status": "ready",
                        "auth": {"status": "unknown"},
                        "version": "1.0.0",
                        "message": pi_msg,
                        "checkedAt": self._iso_at(fail_edge),
                    }),
                    encoding="utf-8",
                )
                res_pi_late = self._run_check_providers(
                    now_offset_s=200.0, applied_patches={"pr-50250"}, runtime_env=env_map
                )
                self.assertEqual(res_pi_late.status, "FAIL", f"Expected Pi FAIL past window +{fail_edge}s: {res_pi_late}")

        # Negative Pi cases: wrong message, past grace, future checkedAt, wrong provider, wrong auth -> FAIL
        for bad_prov, bad_st, bad_auth, bad_msg, now_off, chk_off in (
            ("pi", "ready", "unknown", "Pi failed for some unrelated reason.", 125.0, 20.0),
            ("pi", "ready", "unknown", next(iter(t3v.PI_COLD_DISCOVERY_MESSAGES)), 400.0, 20.0),
            ("pi", "ready", "unknown", next(iter(t3v.PI_COLD_DISCOVERY_MESSAGES)), 10.0, 15.1),
            ("codex", "ready", "unknown", next(iter(t3v.PI_COLD_DISCOVERY_MESSAGES)), 125.0, 20.0),
            ("pi", "ready", "unauthenticated", next(iter(t3v.PI_COLD_DISCOVERY_MESSAGES)), 125.0, 20.0),
        ):
            self._write_caches(target_provider="")
            (self.caches_dir / f"{bad_prov}.json").write_text(
                json.dumps({
                    "instanceId": bad_prov,
                    "driver": bad_prov,
                    "enabled": True,
                    "installed": True,
                    "models": [],
                    "status": bad_st,
                    "auth": {"status": bad_auth},
                    "version": "1.0.0",
                    "message": bad_msg,
                    "checkedAt": self._iso_at(chk_off),
                }),
                encoding="utf-8",
            )
            res_pi_neg = self._run_check_providers(now_offset_s=now_off, applied_patches={"pr-50250"})
            self.assertEqual(res_pi_neg.status, "FAIL", f"Expected FAIL for {(bad_prov, bad_st, bad_auth, bad_msg, now_off, chk_off)}: {res_pi_neg}")

        # pr-50250 "~30s" copy: <=35s after checkedAt -> "auto-retries in ~30s";
        # 35s < age <= health_probe_timeout_s + 35s -> "30s startup retry in progress";
        # > health_probe_timeout_s + 35s -> "auto-retries on next provider refresh".
        self._write_caches(target_provider="")
        (self.caches_dir / "antigravity.json").write_text(
            json.dumps({
                "instanceId": "antigravity",
                "driver": "antigravity",
                "enabled": True,
                "installed": True,
                "models": [],
                "status": "error",
                "auth": {"status": "unknown"},
                "version": "1.0.0",
                "message": "Antigravity did not respond to its local health check within 90 seconds.",
                "checkedAt": self._iso_at(95.0),
            }),
            encoding="utf-8",
        )
        res_err_30s = self._run_check_providers(now_offset_s=120.0, applied_patches={"pr-50250"})
        self.assertEqual(res_err_30s.status, "WARN")
        self.assertTrue(any("auto-retries in ~30s" in d for d in res_err_30s.details), f"{res_err_30s.details}")

        res_err_inprog = self._run_check_providers(now_offset_s=150.0, applied_patches={"pr-50250"})
        self.assertEqual(res_err_inprog.status, "WARN")
        self.assertTrue(any("30s startup retry in progress" in d for d in res_err_inprog.details), f"{res_err_inprog.details}")

        # Once past health_probe_timeout_s + 35s (90 + 35 = 125s after checkedAt=95s -> now=225s): "next provider refresh"
        res_err_elapsed = self._run_check_providers(now_offset_s=225.0, applied_patches={"pr-50250"})
        self.assertEqual(res_err_elapsed.status, "WARN")
        self.assertTrue(
            any("auto-retries on next provider refresh" in d for d in res_err_elapsed.details),
            f"{res_err_elapsed.details}",
        )

        # installed=False disables pr-50250 30s retry; opencode with auth="authenticated" also uses ~5m refresh.
        (self.caches_dir / "antigravity.json").write_text(
            json.dumps({
                "instanceId": "antigravity",
                "driver": "antigravity",
                "enabled": True,
                "status": "error",
                "installed": False,
                "models": [],
                "auth": {"status": "unknown"},
                "version": "1.0.0",
                "message": "Antigravity did not respond to its local health check within 90 seconds.",
                "checkedAt": self._iso_at(95.0),
            }),
            encoding="utf-8",
        )
        res_err_noinst = self._run_check_providers(now_offset_s=115.0, applied_patches={"pr-50250"})
        self.assertEqual(res_err_noinst.status, "WARN")
        self.assertTrue(any("auto-retries on ~5m refresh" in d for d in res_err_noinst.details), f"{res_err_noinst.details}")

        self._write_caches(target_provider="")
        (self.caches_dir / "opencode.json").write_text(
            json.dumps({
                "instanceId": "opencode",
                "driver": "opencode",
                "enabled": True,
                "installed": True,
                "models": [],
                "status": "error",
                "auth": {"status": "authenticated"},
                "version": "1.0.0",
                "message": "OpenCode server timed out during startup.",
                "checkedAt": self._iso_at(35.0),
            }),
            encoding="utf-8",
        )
        res_oc_auth_err = self._run_check_providers(now_offset_s=50.0, applied_patches={"pr-50250"})
        self.assertEqual(res_oc_auth_err.status, "WARN")
        self.assertTrue(any("auto-retries on ~5m refresh" in d for d in res_oc_auth_err.details), f"{res_oc_auth_err.details}")

        # auth="unauthenticated" error timeout keeps ~5m wording even with pr-50250 (managedProvider.ts:177-186)
        self._write_caches(target_provider="")
        (self.caches_dir / "antigravity.json").write_text(
            json.dumps({
                "instanceId": "antigravity",
                "driver": "antigravity",
                "enabled": True,
                "installed": True,
                "models": [],
                "status": "error",
                "auth": {"status": "unauthenticated"},
                "version": "1.0.0",
                "message": "Antigravity did not respond to its local health check within 90 seconds.",
                "checkedAt": self._iso_at(95.0),
            }),
            encoding="utf-8",
        )
        res_err_unauth = self._run_check_providers(now_offset_s=150.0, applied_patches={"pr-50250"})
        self.assertEqual(res_err_unauth.status, "WARN")
        self.assertTrue(any("auto-retries on ~5m refresh" in d for d in res_err_unauth.details), f"{res_err_unauth.details}")

        (self.caches_dir / "antigravity.json").write_text(
            json.dumps({
                "instanceId": "antigravity",
                "driver": "antigravity",
                "enabled": True,
                "installed": True,
                "models": [],
                "status": "error",
                "auth": {"status": "unknown"},
                "version": "1.0.0",
                "message": "Antigravity did not respond to its local health check within 90 seconds.",
                "checkedAt": self._iso_at(95.0),
            }),
            encoding="utf-8",
        )
        for no_pr50250 in (set(), None):
            res_err_5m = self._run_check_providers(now_offset_s=150.0, applied_patches=no_pr50250)
            self.assertEqual(res_err_5m.status, "WARN")
            self.assertTrue(any("auto-retries on ~5m refresh" in d for d in res_err_5m.details), f"{res_err_5m.details}")

        # 6. Ready-provider checkedAt validation (for server_alive=True, including missing checkedAt):
        #    in-session -> PASS; stale (< started_at - 5s), future (> now + 5s), missing, or invalid -> WARN;
        #    stopped server (server_alive=False) does not flag stale ready checkedAt.
        for ready_chk, expected_st, expected_frag in (
            (self._iso_at(15.0), "PASS", None),
            (self._iso_at(-5.0), "PASS", None),
            (self._iso_at(-5.1), "WARN", "stale cache checkedAt"),
            (self._iso_at(130.1), "WARN", "future checkedAt"),
            ("not-a-date", "WARN", "invalid checkedAt"),
            (None, "WARN", "invalid checkedAt"),
            ("__MISSING__", "WARN", "invalid checkedAt"),
        ):
            self._write_caches(target_provider="")
            ag_p = self.caches_dir / "antigravity.json"
            ag_d = json.loads(ag_p.read_text(encoding="utf-8"))
            if ready_chk == "__MISSING__":
                ag_d.pop("checkedAt", None)
            else:
                ag_d["checkedAt"] = ready_chk
            ag_p.write_text(json.dumps(ag_d), encoding="utf-8")
            res_rc = self._run_check_providers(now_offset_s=125.0, applied_patches=set())
            self.assertEqual(res_rc.status, expected_st, f"ready checkedAt={ready_chk!r} -> {res_rc}")
            if expected_frag:
                self.assertTrue(any(expected_frag in d for d in res_rc.details), f"{res_rc.details}")

        self._write_caches(target_provider="")
        ag_p = self.caches_dir / "antigravity.json"
        ag_d = json.loads(ag_p.read_text(encoding="utf-8"))
        ag_d["checkedAt"] = self._iso_at(-3600.0)
        ag_p.write_text(json.dumps(ag_d), encoding="utf-8")
        res_stopped_rc = self._run_check_providers(now_offset_s=125.0, applied_patches=set(), server_alive=False)
        self.assertEqual(res_stopped_rc.status, "WARN")
        self.assertFalse(any("stale cache checkedAt" in d for d in res_stopped_rc.details))

        # 7. Shared strict usageLimits validation across BOTH Codex cold-catalog AND ready paths:
        #    explicit null, {}, missing/bad checkedAt, bad windows, falsy/empty unavailable, blank/bad
        #    unavailable.message -> FAIL; missing message -> "no detail reported"; zeroSpendCap -> PASS;
        #    needsUsageAccess -> clear WARN.
        bad_ul_payloads: list[Any] = [
            None,
            {},
            {"windows": []},
            {"checkedAt": "bad-ts", "windows": []},
            {"checkedAt": self._iso_at(15.0), "windows": "bad"},
            {"checkedAt": self._iso_at(15.0), "windows": [], "zeroSpendCap": "true"},
            {"checkedAt": self._iso_at(15.0), "windows": [], "needsUsageAccess": "true"},
            {"checkedAt": self._iso_at(15.0), "windows": [], "needsUsageAccess": False},
            {"checkedAt": self._iso_at(15.0), "windows": [], "credentialFingerprint": "   "},
            {"checkedAt": self._iso_at(15.0), "windows": [], "externalUsage": {"label": "x"}},
            {"checkedAt": self._iso_at(15.0), "windows": [], "resetCredits": {"availableCount": -1}},
            {"checkedAt": self._iso_at(15.0), "windows": [], "resetCredits": {"availableCount": 1, "options": "bad"}},
            {"checkedAt": self._iso_at(15.0), "windows": [], "unavailable": {}},
            {"checkedAt": self._iso_at(15.0), "windows": [], "unavailable": None},
            {"checkedAt": self._iso_at(15.0), "windows": [], "unavailable": False},
            {"checkedAt": self._iso_at(15.0), "windows": [], "unavailable": []},
            {"checkedAt": self._iso_at(15.0), "windows": [], "unavailable": 0},
            {"checkedAt": self._iso_at(15.0), "windows": [], "unavailable": {"reason": "probeFailed", "message": ""}},
            {"checkedAt": self._iso_at(15.0), "windows": [], "unavailable": {"reason": "probeFailed", "message": "   "}},
            {"checkedAt": self._iso_at(15.0), "windows": [], "unavailable": {"reason": "probeFailed", "message": 123}},
        ]
        for bad_ul in bad_ul_payloads:
            # Ready path (opencode)
            self._write_caches(target_provider="")
            oc_p = self.caches_dir / "opencode.json"
            oc_d = json.loads(oc_p.read_text(encoding="utf-8"))
            oc_d["usageLimits"] = bad_ul
            oc_p.write_text(json.dumps(oc_d), encoding="utf-8")
            res_ready_bad = self._run_check_providers(now_offset_s=125.0, applied_patches=set())
            self.assertEqual(res_ready_bad.status, "FAIL", f"Ready path must FAIL for usageLimits={bad_ul!r}: {res_ready_bad}")

            # Codex cold-catalog path
            self._write_caches(target_provider="")
            (self.caches_dir / "codex.json").write_text(
                json.dumps({
                    "instanceId": "codex",
                    "driver": "codex",
                    "enabled": True,
                    "installed": True,
                    "models": [],
                    "status": "warning",
                    "auth": {"status": "authenticated"},
                    "version": "0.160.0",
                    "message": "Codex did not return its model catalog in time.",
                    "checkedAt": self._iso_at(15.0),
                    "usageLimits": bad_ul,
                }),
                encoding="utf-8",
            )
            res_codex_bad = self._run_check_providers(
                now_offset_s=125.0, applied_patches=set(), runtime_env={"T3CODE_CODEX_PROBE_TIMEOUT_MS": "60000"}
            )
            self.assertEqual(res_codex_bad.status, "FAIL", f"Codex cold path must FAIL for usageLimits={bad_ul!r}: {res_codex_bad}")

        # Malformed unavailable (None / {}) MUST still FAIL even when server_alive=False!
        for stopped_bad_unavail in (None, {}, False):
            self._write_caches(target_provider="")
            oc_p = self.caches_dir / "opencode.json"
            oc_d = json.loads(oc_p.read_text(encoding="utf-8"))
            oc_d["usageLimits"] = {"checkedAt": self._iso_at(15.0), "windows": [], "unavailable": stopped_bad_unavail}
            oc_p.write_text(json.dumps(oc_d), encoding="utf-8")
            res_stop_bad = self._run_check_providers(now_offset_s=125.0, applied_patches=set(), server_alive=False)
            self.assertEqual(res_stop_bad.status, "FAIL", f"Stopped server must still FAIL for malformed unavailable={stopped_bad_unavail!r}: {res_stop_bad}")

        # ForwardCompatibleArray(ServerProviderUsageWindow): invalid items drop cleanly ([None]/[42]/[{"id":1}] -> 0 windows WARN,
        # never false PASS!), while [valid_window, 42] keeps valid_window -> PASS!
        valid_win = {"id": "five_hour", "kind": "session", "label": "Session", "usedPercent": 10}
        for invalid_win_list in ([None], [42], [{"id": 1}], [{"label": "5h", "usedPercent": 10}]):
            self._write_caches(target_provider="")
            oc_p = self.caches_dir / "opencode.json"
            oc_d = json.loads(oc_p.read_text(encoding="utf-8"))
            oc_d["usageLimits"] = {"checkedAt": self._iso_at(15.0), "windows": invalid_win_list}
            oc_p.write_text(json.dumps(oc_d), encoding="utf-8")
            res_fca_warn = self._run_check_providers(now_offset_s=125.0, applied_patches=set())
            self.assertEqual(res_fca_warn.status, "WARN", f"Invalid window items {invalid_win_list!r} must drop to 0 windows WARN: {res_fca_warn}")
            self.assertIn("opencode: usageLimits has 0 windows", res_fca_warn.summary)

        self._write_caches(target_provider="")
        oc_p = self.caches_dir / "opencode.json"
        oc_d = json.loads(oc_p.read_text(encoding="utf-8"))
        oc_d["usageLimits"] = {"checkedAt": self._iso_at(15.0), "windows": [valid_win, 42, {"future": True}]}
        oc_p.write_text(json.dumps(oc_d), encoding="utf-8")
        res_fca_pass = self._run_check_providers(now_offset_s=125.0, applied_patches=set())
        self.assertEqual(res_fca_pass.status, "PASS", f"Valid + future window items should PASS: {res_fca_pass}")

        # Ready ok usageLimits checkedAt stale (< started_at - 5s) or future (> now + 5s) -> WARN!
        for ok_ul_off, exp_frag in ((-6.0, "stale usageLimits checkedAt"), (131.0, "future usageLimits checkedAt")):
            self._write_caches(target_provider="")
            oc_p = self.caches_dir / "opencode.json"
            oc_d = json.loads(oc_p.read_text(encoding="utf-8"))
            oc_d["usageLimits"] = {"checkedAt": self._iso_at(ok_ul_off), "windows": [valid_win]}
            oc_p.write_text(json.dumps(oc_d), encoding="utf-8")
            res_ok_ul_ts = self._run_check_providers(now_offset_s=125.0, applied_patches=set())
            self.assertEqual(res_ok_ul_ts.status, "WARN", f"Ready ok ul_ts={ok_ul_off} -> {res_ok_ul_ts}")
            self.assertIn(exp_frag, res_ok_ul_ts.summary)

        # Codex cold-catalog with refreshed ok usageLimits (no unavailable): in-session [started-5s, now+5s] -> WARN
        # (including +150s refresh!); stale (-5.1s) or future (> now+5s) -> FAIL.
        for cx_ul_off, now_off, exp_st in ((15.0, 125.0, "WARN"), (150.0, 200.0, "WARN"), (-5.1, 125.0, "FAIL"), (15.1, 10.0, "FAIL")):
            self._write_caches(target_provider="")
            (self.caches_dir / "codex.json").write_text(
                json.dumps({
                    "instanceId": "codex",
                    "driver": "codex",
                    "enabled": True,
                    "installed": True,
                    "models": [],
                    "status": "warning",
                    "auth": {"status": "authenticated"},
                    "version": "0.160.0",
                    "message": "Codex did not return its model catalog in time.",
                    "checkedAt": self._iso_at(10.0),
                    "usageLimits": {"checkedAt": self._iso_at(cx_ul_off), "windows": []},
                }),
                encoding="utf-8",
            )
            res_cx_ok = self._run_check_providers(
                now_offset_s=now_off, applied_patches=set(), runtime_env={"T3CODE_CODEX_PROBE_TIMEOUT_MS": "60000"}
            )
            self.assertEqual(res_cx_ok.status, exp_st, f"Codex cold usageLimits checkedAt={cx_ul_off} now={now_off} -> {res_cx_ok}")

        # unavailable without "message" key formats "no detail reported" (never raw dict repr!)
        for ul_off, exp_st, exp_frag in (
            (15.0, "WARN", "cold-start usage probe timed out at boot (no detail reported)"),
            (95.0, "FAIL", "opencode: usageLimits unavailable (probeFailed: no detail reported)"),
        ):
            self._write_caches(target_provider="")
            oc_p = self.caches_dir / "opencode.json"
            oc_d = json.loads(oc_p.read_text(encoding="utf-8"))
            oc_d["usageLimits"] = {
                "checkedAt": self._iso_at(ul_off),
                "windows": [],
                "unavailable": {"reason": "probeFailed"},
            }
            oc_p.write_text(json.dumps(oc_d), encoding="utf-8")
            res_nomsg = self._run_check_providers(now_offset_s=125.0, applied_patches=set())
            self.assertEqual(res_nomsg.status, exp_st, f"{res_nomsg}")
            joined_nomsg = "\n".join(res_nomsg.details)
            self.assertIn(exp_frag, joined_nomsg)
            self.assertNotIn("{'reason'", joined_nomsg)

        # zeroSpendCap: True with empty windows -> clean PASS; needsUsageAccess: True -> clear WARN
        self._write_caches(target_provider="")
        cl_p = self.caches_dir / "claudeAgent.json"
        cl_d = json.loads(cl_p.read_text(encoding="utf-8"))
        cl_d["usageLimits"] = {"checkedAt": self._iso_at(15.0), "windows": [], "zeroSpendCap": True}
        cl_p.write_text(json.dumps(cl_d), encoding="utf-8")
        res_zsc = self._run_check_providers(now_offset_s=125.0, applied_patches=set())
        self.assertEqual(res_zsc.status, "PASS", f"zeroSpendCap=True should PASS cleanly: {res_zsc}")

        self._write_caches(target_provider="")
        ag_p = self.caches_dir / "antigravity.json"
        ag_d = json.loads(ag_p.read_text(encoding="utf-8"))
        ag_d["usageLimits"] = {"checkedAt": self._iso_at(15.0), "windows": [], "needsUsageAccess": True}
        ag_p.write_text(json.dumps(ag_d), encoding="utf-8")
        res_nua = self._run_check_providers(now_offset_s=125.0, applied_patches=set())
        self.assertEqual(res_nua.status, "WARN", f"needsUsageAccess=True should WARN: {res_nua}")
        self.assertIn("antigravity: usageLimits requires usage access grant", res_nua.summary)

    def test_runtime_proc_environ_utf8_empty_and_provider_instance_env_overlay(self) -> None:
        # 1. /proc/<pid>/environ decoding with errors="replace" + authoritative empty environ:
        proc_dir = Path(self._tmp.name) / "proc" / "4242"
        proc_dir.mkdir(parents=True)
        fake_env_file = proc_dir / "environ"
        real_path = t3v.Path

        def _fake_path(arg: Any, *rest: Any) -> Path:
            if arg == "/proc/4242/environ" and not rest:
                return fake_env_file
            return real_path(arg, *rest)

        rt = {"pid": 4242, "startedAt": self.runtime["startedAt"]}

        # (a) Invalid UTF-8 in value -> replacement char \ufffd -> fails numeric regex -> default_s.
        fake_env_file.write_bytes(
            b"T3CODE_OPENCODE_PROBE_TIMEOUT_MS=60000\xff\x00"
            b"T3CODE_CODEX_PROBE_TIMEOUT_MS\xff=60000\x00"
            b"T3CODE_CLAUDE_PROBE_TIMEOUT_MS=45000\x00"
        )
        with (
            mock.patch.object(t3v, "Path", side_effect=_fake_path),
            mock.patch.object(t3v, "USERDATA", self.userdata_dir),
            mock.patch.dict(os.environ, {"T3CODE_OPENCODE_PROBE_TIMEOUT_MS": "60000"}, clear=False),
        ):
            env_map, src = t3v.read_runtime_probe_env(rt)
            self.assertEqual(src, "server_proc")
            self.assertEqual(env_map.get("T3CODE_OPENCODE_PROBE_TIMEOUT_MS"), "60000\ufffd")
            self.assertNotIn("T3CODE_CODEX_PROBE_TIMEOUT_MS", env_map)
            self.assertEqual(env_map.get("T3CODE_CLAUDE_PROBE_TIMEOUT_MS"), "45000")
            self.assertEqual(
                t3v.read_server_probe_timeout_s(rt, "opencode", 5.0, applied_patches={"local-opencode-cold-start"}, probe_kind="health"),
                5.0,
            )
            self.assertEqual(
                t3v.read_server_probe_timeout_s(rt, "codex", 20.0, probe_kind="health"),
                20.0,
            )
            self.assertEqual(
                t3v.read_server_probe_timeout_s(rt, "claudeAgent", 25.0, probe_kind="health"),
                45.0,
            )

        # (b) Empty /proc/<pid>/environ (0 bytes or NUL-only) stays authoritative "server_proc",
        #     NEVER falling back to env_config or verifier os.environ.
        for empty_raw in (b"", b"\x00\x00"):
            fake_env_file.write_bytes(empty_raw)
            with (
                mock.patch.object(t3v, "Path", side_effect=_fake_path),
                mock.patch.object(t3v, "USERDATA", self.userdata_dir),
                mock.patch.object(
                    t3v, "read_probe_env_assignments", return_value=[("T3CODE_OPENCODE_PROBE_TIMEOUT_MS", "60000")]
                ),
                mock.patch.dict(os.environ, {"T3CODE_OPENCODE_PROBE_TIMEOUT_MS": "60000"}, clear=False),
            ):
                env_map, src = t3v.read_runtime_probe_env(rt)
                self.assertEqual((env_map, src), ({}, "server_proc"))
                self.assertEqual(
                    t3v.read_server_probe_timeout_s(rt, "opencode", 5.0, probe_kind="health"),
                    5.0,
                )

        # (c2) Duplicate keys in /proc/<pid>/environ use first-wins (matching Linux getenv / Node process.env).
        for raw_dup, expected_val, expected_s in (
            (b"T3CODE_OPENCODE_PROBE_TIMEOUT_MS=60000\x00T3CODE_OPENCODE_PROBE_TIMEOUT_MS=5000\x00", "60000", 60.0),
            (b"T3CODE_OPENCODE_PROBE_TIMEOUT_MS=5000\x00T3CODE_OPENCODE_PROBE_TIMEOUT_MS=60000\x00", "5000", 5.0),
        ):
            fake_env_file.write_bytes(raw_dup)
            with (
                mock.patch.object(t3v, "Path", side_effect=_fake_path),
                mock.patch.object(t3v, "USERDATA", self.userdata_dir),
            ):
                env_map, src = t3v.read_runtime_probe_env(rt)
                self.assertEqual(src, "server_proc")
                self.assertEqual(env_map.get("T3CODE_OPENCODE_PROBE_TIMEOUT_MS"), expected_val)
                self.assertEqual(
                    t3v.read_server_probe_timeout_s(rt, "opencode", 5.0, probe_kind="health"),
                    expected_s,
                )

        # (c) OSError reading /proc/<pid>/environ falls back cleanly to env_config.
        with (
            mock.patch.object(t3v, "Path", side_effect=_fake_path),
            mock.patch.object(Path, "read_bytes", side_effect=PermissionError("EACCES")),
            mock.patch.object(
                t3v, "read_probe_env_assignments", return_value=[("T3CODE_CODEX_PROBE_TIMEOUT_MS", "55000")]
            ),
            mock.patch.dict(os.environ, {}, clear=False),
        ):
            os.environ.pop("T3CODE_CODEX_PROBE_TIMEOUT_MS", None)
            env_map, src = t3v.read_runtime_probe_env(rt)
            self.assertEqual(src, "env_config")
            self.assertEqual(env_map.get("T3CODE_CODEX_PROBE_TIMEOUT_MS"), "55000")

        # 2. Per-provider-instance settings.json overlay (providerInstances.<provider>.environment):
        settings_path = self.userdata_dir / "settings.json"

        def _write_settings(payload: Any) -> None:
            if isinstance(payload, str):
                settings_path.write_text(payload, encoding="utf-8")
            else:
                settings_path.write_text(json.dumps(payload), encoding="utf-8")

        # (a) Override UP from empty server env (0 -> 60000ms) for opencode health/usage/defaultModel.
        _write_settings({
            "providerInstances": {
                "opencode": {
                    "driver": "opencode",
                    "environment": [{"name": "T3CODE_OPENCODE_PROBE_TIMEOUT_MS", "value": "60000"}],
                }
            }
        })
        with (
            mock.patch.object(t3v, "USERDATA", self.userdata_dir),
            mock.patch.object(t3v, "read_runtime_probe_env", return_value=({}, "server_proc")),
        ):
            self.assertEqual(
                t3v.read_server_probe_timeout_s(rt, "opencode", 5.0, applied_patches={"local-opencode-cold-start"}, probe_kind="health"),
                60.0,
            )
            self.assertEqual(
                t3v.read_server_probe_timeout_s(rt, "opencode", 5.0, applied_patches={"local-opencode-cold-start"}, probe_kind="usage"),
                20.0,
            )
            self.assertEqual(
                t3v._opencode_default_model_timeout_bounds_ns(rt, {"local-opencode-cold-start"}),
                (10_000, 9_900_000_000, 11_500_000_000),
            )
            # Other provider (codex) unaffected by opencode overlay.
            self.assertEqual(t3v.read_server_probe_timeout_s(rt, "codex", 20.0, probe_kind="health"), 20.0)

        # (b) Override DOWN (60000 -> 15000) & duplicate entries (last wins: 15000 -> 12000).
        _write_settings({
            "providerInstances": {
                "opencode": {
                    "driver": "opencode",
                    "environment": [
                        {"name": "T3CODE_OPENCODE_PROBE_TIMEOUT_MS", "value": "15000"},
                        {"name": "T3CODE_OPENCODE_PROBE_TIMEOUT_MS", "value": "12000"},
                    ],
                }
            }
        })
        with (
            mock.patch.object(t3v, "USERDATA", self.userdata_dir),
            mock.patch.object(
                t3v, "read_runtime_probe_env", return_value=({"T3CODE_OPENCODE_PROBE_TIMEOUT_MS": "60000"}, "server_proc")
            ),
        ):
            self.assertEqual(
                t3v.read_server_probe_timeout_s(rt, "opencode", 5.0, applied_patches={"local-opencode-cold-start"}, probe_kind="health"),
                12.0,
            )
            self.assertEqual(
                t3v._opencode_default_model_timeout_bounds_ns(rt, {"local-opencode-cold-start"}),
                (5_500, 5_400_000_000, 7_000_000_000),
            )

        # (c) Clear/unset inherited 60000 via valid empty "", omitted "value", valid SecretReference
        #     ({provider, reference}), or redacted sensitive entry (valueRedacted: true, materialized from
        #     ServerSecretStore at runtime) -> ALL fail closed to default_s both with and without /proc 60000.
        for clear_entry in (
            {"name": "T3CODE_OPENCODE_PROBE_TIMEOUT_MS", "value": ""},
            {"name": "T3CODE_OPENCODE_PROBE_TIMEOUT_MS"},
            {
                "name": "T3CODE_OPENCODE_PROBE_TIMEOUT_MS",
                "value": "",
                "secret": {"provider": "keychain", "reference": "opencode/timeout"},
            },
            {
                "name": "T3CODE_OPENCODE_PROBE_TIMEOUT_MS",
                "secret": {"provider": "1Password", "reference": "op://vault/timeout"},
            },
            {
                "name": "T3CODE_OPENCODE_PROBE_TIMEOUT_MS",
                "value": "",
                "sensitive": True,
                "valueRedacted": True,
            },
            {
                "name": "T3CODE_OPENCODE_PROBE_TIMEOUT_MS",
                "value": "60000",
                "sensitive": True,
                "valueRedacted": True,
            },
        ):
            _write_settings({
                "providerInstances": {
                    "opencode": {"driver": "opencode", "environment": [clear_entry]}
                }
            })
            for proc_env in ({"T3CODE_OPENCODE_PROBE_TIMEOUT_MS": "60000"}, {}):
                with (
                    mock.patch.object(t3v, "USERDATA", self.userdata_dir),
                    mock.patch.object(
                        t3v, "read_runtime_probe_env", return_value=(proc_env, "server_proc")
                    ),
                ):
                    self.assertEqual(
                        t3v.read_server_probe_timeout_s(rt, "opencode", 5.0, applied_patches={"local-opencode-cold-start"}, probe_kind="health"),
                        5.0,
                        f"Expected clear_entry={clear_entry!r} with proc={proc_env!r} to fail closed to 5.0",
                    )
                    self.assertEqual(
                        t3v._opencode_default_model_timeout_bounds_ns(rt, {"local-opencode-cold-start"}),
                        (1_000, 900_000_000, 2_500_000_000),
                    )

        # (d) UTF-8 BOM + JSONC comments/trailing commas + ES trim() (\ufeff) on providerInstances keys
        #     and environment variable names + string containing "//" / "/*" must parse cleanly.
        _write_settings(
            "\ufeff// top comment\n"
            "{\n"
            "  /* block comment */\n"
            '  "providerInstances": {\n'
            '    "\\ufeff opencode \\ufeff": {\n'
            '      "driver": "\\ufeffopencode",\n'
            '      "environment": [\n'
            '        {"name": "HTTP_URL", "value": "http://127.0.0.1:4096/*keep*/"},\n'
            '        {"name": "\\ufeffT3CODE_OPENCODE_PROBE_TIMEOUT_MS\\ufeff", "value": "15000",},\n'
            "      ],\n"
            "    },\n"
            "  },\n"
            "}\n"
        )
        with (
            mock.patch.object(t3v, "USERDATA", self.userdata_dir),
            mock.patch.object(t3v, "read_runtime_probe_env", return_value=({}, "server_proc")),
        ):
            self.assertEqual(
                t3v.read_server_probe_timeout_s(rt, "opencode", 5.0, applied_patches={"local-opencode-cold-start"}, probe_kind="health"),
                15.0,
            )
            self.assertEqual(
                t3v._opencode_default_model_timeout_bounds_ns(rt, {"local-opencode-cold-start"}),
                (7_000, 6_900_000_000, 8_500_000_000),
            )

        # (e) Schema-invalid settings.json (missing driver, mismatched driver, non-list environment,
        #     value: null, {provider, id} missing reference, secret: null, invalid var name,
        #     duplicate trimmed keys, malformed JSON) MUST reject the whole settings overlay
        #     (matching upstream decodeSettingsFile): never widens empty /proc, keeps /proc=60000.
        malformed_settings_cases: list[Any] = [
            "{not-json",
            [],
            {"providerInstances": []},
            {"providerInstances": {"opencode": {"driver": "opencode", "environment": "bad"}}},
            # Missing driver
            {"providerInstances": {"opencode": {"environment": [{"name": "T3CODE_OPENCODE_PROBE_TIMEOUT_MS", "value": "60000"}]}}},
            # Mismatched driver
            {"providerInstances": {"opencode": {"driver": "codex", "environment": [{"name": "T3CODE_OPENCODE_PROBE_TIMEOUT_MS", "value": "60000"}]}}},
            # value: null alongside valid entry -> whole settings rejected
            {
                "providerInstances": {
                    "opencode": {
                        "driver": "opencode",
                        "environment": [
                            {"name": "T3CODE_OPENCODE_PROBE_TIMEOUT_MS", "value": "60000"},
                            {"name": "OTHER", "value": None},
                        ],
                    }
                }
            },
            # {provider, id} (invalid SecretReference, missing reference)
            {
                "providerInstances": {
                    "opencode": {
                        "driver": "opencode",
                        "environment": [
                            {"name": "T3CODE_OPENCODE_PROBE_TIMEOUT_MS", "value": "60000"},
                            {"name": "OTHER", "value": "", "secret": {"provider": "keychain", "id": "k"}},
                        ],
                    }
                }
            },
            # secret: null
            {
                "providerInstances": {
                    "opencode": {
                        "driver": "opencode",
                        "environment": [
                            {"name": "T3CODE_OPENCODE_PROBE_TIMEOUT_MS", "value": "60000", "secret": None},
                        ],
                    }
                }
            },
            # Duplicate trimmed keys ("opencode" and " opencode ") with invalid FIRST entry MUST still reject!
            {
                "providerInstances": {
                    "opencode": {"driver": "123bad", "environment": [{"name": "T3CODE_OPENCODE_PROBE_TIMEOUT_MS", "value": "60000"}]},
                    " opencode ": {"driver": "opencode", "environment": [{"name": "T3CODE_OPENCODE_PROBE_TIMEOUT_MS", "value": "60000"}]},
                }
            },
            # SecretReference UTF-16 length > 1024 (1025 ASCII or 513 surrogate-pair emoji = 1026 UTF-16 units)
            {
                "providerInstances": {
                    "opencode": {
                        "driver": "opencode",
                        "environment": [
                            {"name": "T3CODE_OPENCODE_PROBE_TIMEOUT_MS", "value": "60000"},
                            {"name": "SEC", "value": "", "secret": {"provider": "keychain", "reference": "a" * 1025}},
                        ],
                    }
                }
            },
            {
                "providerInstances": {
                    "opencode": {
                        "driver": "opencode",
                        "environment": [
                            {"name": "T3CODE_OPENCODE_PROBE_TIMEOUT_MS", "value": "60000"},
                            {"name": "SEC", "value": "", "secret": {"provider": "keychain", "reference": "😀" * 513}},
                        ],
                    }
                }
            },
            # Invalid sibling ServerSettings / LegacyProviderSettingsJson fields reject whole settings file!
            {"usageLimitSources": None, "providerInstances": {"opencode": {"driver": "opencode", "environment": [{"name": "T3CODE_OPENCODE_PROBE_TIMEOUT_MS", "value": "60000"}]}}},
            {"usageLimitSources": [], "providerInstances": {"opencode": {"driver": "opencode", "environment": [{"name": "T3CODE_OPENCODE_PROBE_TIMEOUT_MS", "value": "60000"}]}}},
            {"usageLimitSources": {"other": 5}, "providerInstances": {"opencode": {"driver": "opencode", "environment": [{"name": "T3CODE_OPENCODE_PROBE_TIMEOUT_MS", "value": "60000"}]}}},
            {"usageLimitSources": {"antigravity": None}, "providerInstances": {"opencode": {"driver": "opencode", "environment": [{"name": "T3CODE_OPENCODE_PROBE_TIMEOUT_MS", "value": "60000"}]}}},
            {"usageLimitSources": {"x": {"kind": "bogus", "url": "http://127.0.0.1:8317"}}, "providerInstances": {"opencode": {"driver": "opencode", "environment": [{"name": "T3CODE_OPENCODE_PROBE_TIMEOUT_MS", "value": "60000"}]}}},
            {"continueThreadsAfterServerUpdate": 123, "providerInstances": {"opencode": {"driver": "opencode", "environment": [{"name": "T3CODE_OPENCODE_PROBE_TIMEOUT_MS", "value": "60000"}]}}},
            {"enableDeviceSupport": "yes", "providerInstances": {"opencode": {"driver": "opencode", "environment": [{"name": "T3CODE_OPENCODE_PROBE_TIMEOUT_MS", "value": "60000"}]}}},
            {"providers": None, "providerInstances": {"opencode": {"driver": "opencode", "environment": [{"name": "T3CODE_OPENCODE_PROBE_TIMEOUT_MS", "value": "60000"}]}}},
            {"github": 123, "providerInstances": {"opencode": {"driver": "opencode", "environment": [{"name": "T3CODE_OPENCODE_PROBE_TIMEOUT_MS", "value": "60000"}]}}},
            {"idleCompaction": None, "providerInstances": {"opencode": {"driver": "opencode", "environment": [{"name": "T3CODE_OPENCODE_PROBE_TIMEOUT_MS", "value": "60000"}]}}},
            {"workflowSkippedRunsKept": 10001, "providerInstances": {"opencode": {"driver": "opencode", "environment": [{"name": "T3CODE_OPENCODE_PROBE_TIMEOUT_MS", "value": "60000"}]}}},
            {"defaultTheme": "😀" * 33, "providerInstances": {"opencode": {"driver": "opencode", "environment": [{"name": "T3CODE_OPENCODE_PROBE_TIMEOUT_MS", "value": "60000"}]}}},
            {"sidebarAutoSettleAfterDays": 0, "providerInstances": {"opencode": {"driver": "opencode", "environment": [{"name": "T3CODE_OPENCODE_PROBE_TIMEOUT_MS", "value": "60000"}]}}},
            {"sidebarAutoSettleAfterDays": 10**400, "providerInstances": {"opencode": {"driver": "opencode", "environment": [{"name": "T3CODE_OPENCODE_PROBE_TIMEOUT_MS", "value": "60000"}]}}},
            {"automaticGitFetchInterval": "bad", "providerInstances": {"opencode": {"driver": "opencode", "environment": [{"name": "T3CODE_OPENCODE_PROBE_TIMEOUT_MS", "value": "60000"}]}}},
            {"providerHealthRefreshInterval": True, "providerInstances": {"opencode": {"driver": "opencode", "environment": [{"name": "T3CODE_OPENCODE_PROBE_TIMEOUT_MS", "value": "60000"}]}}},
            {"favorites": [123], "providerInstances": {"opencode": {"driver": "opencode", "environment": [{"name": "T3CODE_OPENCODE_PROBE_TIMEOUT_MS", "value": "60000"}]}}},
            {"speechProjectCustomWords": ["word"], "providerInstances": {"opencode": {"driver": "opencode", "environment": [{"name": "T3CODE_OPENCODE_PROBE_TIMEOUT_MS", "value": "60000"}]}}},
            {"usageHistoryRetentionDays": 0, "providerInstances": {"opencode": {"driver": "opencode", "environment": [{"name": "T3CODE_OPENCODE_PROBE_TIMEOUT_MS", "value": "60000"}]}}},
            {"snoozePresets": [{}] * 9, "providerInstances": {"opencode": {"driver": "opencode", "environment": [{"name": "T3CODE_OPENCODE_PROBE_TIMEOUT_MS", "value": "60000"}]}}},
            # Non-boolean sensitive / valueRedacted, and non-ES whitespace (\u001f) on key/name
            {"providerInstances": {"opencode": {"driver": "opencode", "environment": [{"name": "T3CODE_OPENCODE_PROBE_TIMEOUT_MS", "value": "60000", "sensitive": "true"}]}}},
            {"providerInstances": {"opencode": {"driver": "opencode", "environment": [{"name": "T3CODE_OPENCODE_PROBE_TIMEOUT_MS", "value": "60000", "valueRedacted": "true"}]}}},
            {"providerInstances": {"\u001fopencode": {"driver": "opencode", "environment": [{"name": "T3CODE_OPENCODE_PROBE_TIMEOUT_MS", "value": "60000"}]}}},
            {"providerInstances": {"opencode": {"driver": "opencode", "environment": [{"name": "\u001fT3CODE_OPENCODE_PROBE_TIMEOUT_MS", "value": "60000"}]}}},
        ]
        for bad_settings in malformed_settings_cases:
            _write_settings(bad_settings)
            with (
                mock.patch.object(t3v, "USERDATA", self.userdata_dir),
                mock.patch.object(t3v, "read_runtime_probe_env", return_value=({}, "server_proc")),
            ):
                self.assertEqual(
                    t3v.read_server_probe_timeout_s(rt, "opencode", 5.0, applied_patches={"local-opencode-cold-start"}, probe_kind="health"),
                    5.0,
                    f"Malformed settings must not widen empty server env: {bad_settings!r}",
                )
            with (
                mock.patch.object(t3v, "USERDATA", self.userdata_dir),
                mock.patch.object(
                    t3v, "read_runtime_probe_env", return_value=({"T3CODE_OPENCODE_PROBE_TIMEOUT_MS": "60000"}, "server_proc")
                ),
            ):
                self.assertEqual(
                    t3v.read_server_probe_timeout_s(rt, "opencode", 5.0, probe_kind="health"),
                    60.0,
                    f"Malformed settings must reject whole overlay and fall back to server env: {bad_settings!r}",
                )

        # (f) Round-4 upstream parity: duplicate trimmed keys use last-wins; non-sensitive valueRedacted
        #     keeps plain value; exact 1024 ASCII & 512 emoji SecretReference succeed; non-fatal UTF-8
        #     (\xff) in JSONC comment/displayName succeeds; forward-compatible + unknown keys succeed.
        # 1) Duplicate trimmed keys -> last-wins (60000 -> 5000 shrinks /proc=60000; 5000 -> 60000 widens empty /proc)
        _write_settings({
            "providerInstances": {
                "opencode": {"driver": "opencode", "environment": [{"name": "T3CODE_OPENCODE_PROBE_TIMEOUT_MS", "value": "60000"}]},
                " opencode ": {"driver": "opencode", "environment": [{"name": "T3CODE_OPENCODE_PROBE_TIMEOUT_MS", "value": "5000"}]},
            }
        })
        with (
            mock.patch.object(t3v, "USERDATA", self.userdata_dir),
            mock.patch.object(t3v, "read_runtime_probe_env", return_value=({"T3CODE_OPENCODE_PROBE_TIMEOUT_MS": "60000"}, "server_proc")),
        ):
            self.assertEqual(t3v.read_server_probe_timeout_s(rt, "opencode", 5.0, probe_kind="health"), 5.0)

        _write_settings({
            "providerInstances": {
                " opencode ": {"driver": "opencode", "environment": [{"name": "T3CODE_OPENCODE_PROBE_TIMEOUT_MS", "value": "5000"}]},
                "opencode": {"driver": "opencode", "environment": [{"name": "T3CODE_OPENCODE_PROBE_TIMEOUT_MS", "value": "60000"}]},
            }
        })
        with (
            mock.patch.object(t3v, "USERDATA", self.userdata_dir),
            mock.patch.object(t3v, "read_runtime_probe_env", return_value=({}, "server_proc")),
        ):
            self.assertEqual(t3v.read_server_probe_timeout_s(rt, "opencode", 5.0, probe_kind="health"), 60.0)

        # 2) Non-sensitive valueRedacted: true keeps plain value ("60000"), while secret dict still fails closed
        for entry_keep in (
            {"name": "T3CODE_OPENCODE_PROBE_TIMEOUT_MS", "value": "60000", "valueRedacted": True},
            {"name": "T3CODE_OPENCODE_PROBE_TIMEOUT_MS", "value": "60000", "sensitive": False, "valueRedacted": True},
        ):
            _write_settings({"providerInstances": {"opencode": {"driver": "opencode", "environment": [entry_keep]}}})
            with (
                mock.patch.object(t3v, "USERDATA", self.userdata_dir),
                mock.patch.object(t3v, "read_runtime_probe_env", return_value=({}, "server_proc")),
            ):
                self.assertEqual(t3v.read_server_probe_timeout_s(rt, "opencode", 5.0, probe_kind="health"), 60.0)

        _write_settings({
            "providerInstances": {
                "opencode": {
                    "driver": "opencode",
                    "environment": [{"name": "T3CODE_OPENCODE_PROBE_TIMEOUT_MS", "value": "60000", "sensitive": False, "secret": {"provider": "keychain", "reference": "k"}}],
                }
            }
        })
        with (
            mock.patch.object(t3v, "USERDATA", self.userdata_dir),
            mock.patch.object(t3v, "read_runtime_probe_env", return_value=({"T3CODE_OPENCODE_PROBE_TIMEOUT_MS": "60000"}, "server_proc")),
        ):
            self.assertEqual(t3v.read_server_probe_timeout_s(rt, "opencode", 5.0, probe_kind="health"), 5.0)

        # 3) Exact UTF-16 max SecretReference lengths (1024 ASCII & 512 emoji) + FC/unknown sibling keys -> accepted
        for valid_sec_ref in ("a" * 1024, "😀" * 512, " " + "😀" * 512 + " "):
            _write_settings({
                "unknownFutureKey": 123,
                "environmentIcon": 999,
                "defaultThreadEnvMode": {"bad": True},
                "worktreeSubmodules": 42,
                "usageModelFilter": "bogus",
                "responseStreamingMode": "token",
                "compactIdleThreads": "onReturn",
                "usageHistoryRetentionDays": "unlimited",
                "automaticGitFetchInterval": -1,
                "providerHealthRefreshInterval": 10**400,
                "favorites": [{"provider": "codex", "model": "gpt-6-luna"}],
                "speechProjectCustomWords": [{"term": "T3", "aliases": []}],
                "providerInstances": {
                    "opencode": {
                        "driver": "opencode",
                        "environment": [
                            {"name": "T3CODE_OPENCODE_PROBE_TIMEOUT_MS", "value": "60000"},
                            {"name": "SEC", "value": "", "secret": {"provider": "keychain", "reference": valid_sec_ref}},
                        ],
                    }
                },
            })
            with (
                mock.patch.object(t3v, "USERDATA", self.userdata_dir),
                mock.patch.object(t3v, "read_runtime_probe_env", return_value=({}, "server_proc")),
            ):
                self.assertEqual(t3v.read_server_probe_timeout_s(rt, "opencode", 5.0, probe_kind="health"), 60.0)

        # 4) Invalid UTF-8 byte (\xff) in JSONC comment and displayName decodes non-fatally (errors="replace")
        settings_path.write_bytes(
            b'// bad utf8: \xff\n'
            b'{"providerInstances":{"opencode":{"driver":"opencode","displayName":"OC \xff",'
            b'"environment":[{"name":"T3CODE_OPENCODE_PROBE_TIMEOUT_MS","value":"60000"}]}}}\n'
        )
        with (
            mock.patch.object(t3v, "USERDATA", self.userdata_dir),
            mock.patch.object(t3v, "read_runtime_probe_env", return_value=({}, "server_proc")),
        ):
            self.assertEqual(t3v.read_server_probe_timeout_s(rt, "opencode", 5.0, probe_kind="health"), 60.0)

    def test_check_settings_and_extract_applied_patch_ids_malformed_inputs(self) -> None:
        settings_path = self.userdata_dir / "settings.json"
        fake_home = Path(self._tmp.name) / "home"
        fake_home.mkdir(parents=True, exist_ok=True)

        # 1. check_settings handles non-dict JSON, non-dict usageLimitSources, JSONC/BOM, and
        #    never downgrades FAIL to WARN when legacy systemd unit also exists.
        for bad_root in ("[]", '"str"', "123", "null"):
            settings_path.write_text(bad_root, encoding="utf-8")
            with (
                mock.patch.object(t3v, "USERDATA", self.userdata_dir),
                mock.patch.object(t3v, "HOME", fake_home),
            ):
                res = t3v.check_settings()
            self.assertEqual(res.status, "FAIL", f"Expected FAIL for root={bad_root!r}, got {res}")
            self.assertIn("malformed JSON", res.summary)

        for bad_sources in (None, [1], "bad", 123, True):
            settings_path.write_text(json.dumps({"usageLimitSources": bad_sources}), encoding="utf-8")
            with (
                mock.patch.object(t3v, "USERDATA", self.userdata_dir),
                mock.patch.object(t3v, "HOME", fake_home),
            ):
                res = t3v.check_settings()
            self.assertEqual(res.status, "FAIL", f"Expected FAIL for usageLimitSources={bad_sources!r}, got {res}")
            self.assertIn("Malformed usageLimitSources", res.summary)

        # Invalid usageLimitSources entries, invalid providerInstances, and invalid sibling fields FAIL check_settings.
        for bad_settings_obj in (
            {"usageLimitSources": {"other": 5}},
            {"usageLimitSources": {"antigravity": None}},
            {"usageLimitSources": {"x": {"kind": "bogus", "url": "http://127.0.0.1:8317"}}},
            {"providerInstances": []},
            {"enableDeviceSupport": "yes"},
            {"providers": None},
            {"automaticGitFetchInterval": "bad"},
            {"favorites": [123]},
            {"speechProjectCustomWords": ["word"]},
            {"sidebarAutoSettleAfterDays": 10**400},
        ):
            settings_path.write_text(json.dumps(bad_settings_obj), encoding="utf-8")
            with (
                mock.patch.object(t3v, "USERDATA", self.userdata_dir),
                mock.patch.object(t3v, "HOME", fake_home),
            ):
                res_bad_s = t3v.check_settings()
            self.assertEqual(res_bad_s.status, "FAIL", f"Expected FAIL for {bad_settings_obj!r}, got {res_bad_s}")

        # Legacy usageLimitSources.antigravity MUST redact plaintext managementKey (never leak secrets!).
        settings_path.write_text(
            json.dumps({
                "usageLimitSources": {
                    "antigravity": {
                        "kind": "http",
                        "url": "http://127.0.0.1:8317",
                        "managementKey": "SUPER_SECRET_12345",
                    }
                }
            }),
            encoding="utf-8",
        )
        with (
            mock.patch.object(t3v, "USERDATA", self.userdata_dir),
            mock.patch.object(t3v, "HOME", fake_home),
        ):
            res_redact = t3v.check_settings()
        self.assertEqual(res_redact.status, "FAIL")
        self.assertNotIn("SUPER_SECRET_12345", res_redact.summary)
        self.assertFalse(any("SUPER_SECRET_12345" in d for d in res_redact.details))
        self.assertIn("managementKey", res_redact.summary)

        # Legacy antigravity source + existing legacy unit MUST stay FAIL (not downgraded to WARN).
        legacy_unit = fake_home / ".config/systemd/user/t3-antigravity-quota.service"
        legacy_unit.parent.mkdir(parents=True, exist_ok=True)
        legacy_unit.write_text("[Unit]\n", encoding="utf-8")
        settings_path.write_text(json.dumps({"usageLimitSources": {"antigravity": "legacy"}}), encoding="utf-8")
        with (
            mock.patch.object(t3v, "USERDATA", self.userdata_dir),
            mock.patch.object(t3v, "HOME", fake_home),
        ):
            res_both = t3v.check_settings()
        self.assertEqual(res_both.status, "FAIL")
        self.assertEqual(len(res_both.details), 2)
        legacy_unit.unlink()

        # Valid UTF-8 BOM + JSONC settings.json (including non-UTF8 byte in comment) passes cleanly.
        settings_path.write_bytes(b'\xef\xbb\xbf// ok \xff\n{"enableDeviceSupport": true,}\n')
        with (
            mock.patch.object(t3v, "USERDATA", self.userdata_dir),
            mock.patch.object(t3v, "HOME", fake_home),
        ):
            res_jsonc = t3v.check_settings()
        self.assertEqual(res_jsonc.status, "PASS", f"Expected PASS for BOM+JSONC settings, got {res_jsonc}")

        # check_database MUST flag "Settings file rejected:" from t3 doctor --dry-run (even at rc==0
        # and even alongside "(recommended)" repair hints, staying FAIL instead of WARN).
        db_file = self.userdata_dir / "statev2.sqlite"
        con = t3v.sqlite3.connect(str(db_file))
        try:
            con.execute("CREATE TABLE projection_projects (project_id TEXT, title TEXT, deleted_at TEXT)")
            con.commit()
        finally:
            con.close()
        with (
            mock.patch.object(t3v, "USERDATA", self.userdata_dir),
            mock.patch.object(t3v, "HOME", fake_home),
            mock.patch.object(t3v, "OPENCODE_DB", fake_home / "nonexistent.db"),
            mock.patch.object(
                t3v,
                "run_cmd",
                return_value=(
                    0,
                    "Settings file rejected: /tmp/settings.json: Invalid boolean\nRun repair (recommended)\n",
                    "",
                ),
            ),
        ):
            res_db_rej = t3v.check_database(server_alive=False)
        self.assertEqual(res_db_rej.status, "FAIL", f"Expected FAIL on rejected settings in doctor: {res_db_rej}")
        self.assertIn("t3 doctor rejected settings.json:", res_db_rej.summary)

        # 2. extract_applied_patch_ids guards non-dict, non-list, missing/null patches, null items, string "false", int 1, empty id.
        for bad_top in (None, [], "str", 42, {}, {"patches": None}, {"patches": "bad"}, {"patches": {}}, {"patches": 123}):
            self.assertIsNone(t3v.extract_applied_patch_ids(bad_top))  # type: ignore[arg-type]
        self.assertEqual(
            t3v.extract_applied_patch_ids({
                "patches": [
                    None,
                    123,
                    "str",
                    {"id": "str-false", "enabled": "false", "applied": "false"},
                    {"id": "int-one", "enabled": 1, "applied": 1},
                    {"id": "", "enabled": True, "applied": True},
                    {"id": 99, "enabled": True, "applied": True},
                    {"id": "disabled", "enabled": False, "applied": True},
                    {"id": "unapplied", "enabled": True, "applied": False},
                    {"id": "local-opencode-cold-start", "enabled": True, "applied": True},
                ]
            }),
            {"local-opencode-cold-start"},
        )

    def test_send_notification_fail_first_ordering(self) -> None:
        # 1. Three earlier WARNs + later FAIL: critical toast MUST place FAIL first in body.
        results_3w_1f = [
            t3v.CheckResult("package", "PASS", "ok"),
            t3v.CheckResult("server", "WARN", "restarting soon"),
            t3v.CheckResult("database", "WARN", "opencode.db large"),
            t3v.CheckResult("traces", "WARN", "2 warning spans"),
            t3v.CheckResult("providers", "FAIL", "4/5 ready; codex: not signed in"),
        ]
        with (
            mock.patch.object(t3v.shutil, "which", return_value="/usr/bin/notify-send"),
            mock.patch.object(t3v, "run_cmd", return_value=(0, "", "")) as run_mock,
        ):
            t3v.send_notification("FAIL", "0.1.18-nightly", results_3w_1f)
        cmd = run_mock.call_args[0][0]
        self.assertIn("critical", cmd)
        body = cmd[-1]
        self.assertTrue(
            body.startswith("providers: 4/5 ready; codex: not signed in; server: restarting soon; database: opencode.db large\n"),
            f"Unexpected FAIL-first toast body: {body!r}",
        )
        self.assertNotIn("traces: 2 warning spans", body)

        # 2. Multiple FAILs after WARNs preserve relative FAIL order ahead of WARNs.
        results_multi = [
            t3v.CheckResult("server", "WARN", "warn-1"),
            t3v.CheckResult("providers", "FAIL", "fail-1"),
            t3v.CheckResult("traces", "WARN", "warn-2"),
            t3v.CheckResult("skills", "FAIL", "fail-2"),
        ]
        with (
            mock.patch.object(t3v.shutil, "which", return_value="/usr/bin/notify-send"),
            mock.patch.object(t3v, "run_cmd", return_value=(0, "", "")) as run_mock2,
        ):
            t3v.send_notification("FAIL", "0.1.18-nightly", results_multi)
        body2 = run_mock2.call_args[0][0][-1]
        self.assertTrue(
            body2.startswith("providers: fail-1; skills: fail-2; server: warn-1\n"),
            f"Unexpected multi-FAIL toast body: {body2!r}",
        )

        # 3. WARN-only preserves order with normal urgency; PASS sends normal all-passed toast.
        results_warn = [
            t3v.CheckResult("server", "WARN", "warn-1"),
            t3v.CheckResult("traces", "WARN", "warn-2"),
        ]
        with (
            mock.patch.object(t3v.shutil, "which", return_value="/usr/bin/notify-send"),
            mock.patch.object(t3v, "run_cmd", return_value=(0, "", "")) as run_mock3,
        ):
            t3v.send_notification("WARN", "0.1.18-nightly", results_warn)
        cmd3 = run_mock3.call_args[0][0]
        self.assertIn("normal", cmd3)
        self.assertTrue(cmd3[-1].startswith("server: warn-1; traces: warn-2\n"))

        # 4. Sanitization & OSError/ValueError guards for send_notification & _fallback_harness_notify:
        #    lone surrogate "\ud83d", embedded NUL "\u0000", and 200KB text MUST be sanitized & truncated,
        #    and OSError/ValueError from run_cmd MUST NOT propagate.
        huge_summary = "bad\ud83d\x00\x07\x1b" + ("A" * 200_000)
        results_nasty = [t3v.CheckResult("providers", "FAIL", huge_summary)]
        with (
            mock.patch.object(t3v.shutil, "which", return_value="/usr/bin/notify-send"),
            mock.patch.object(t3v, "run_cmd", return_value=(0, "", "")) as run_mock_nasty,
        ):
            t3v.send_notification("FAIL", "0.1.18\ud83d\x00\x07" + ("v" * 500), results_nasty)
        cmd_nasty = run_mock_nasty.call_args[0][0]
        safe_title, safe_body = cmd_nasty[-2], cmd_nasty[-1]
        self.assertLessEqual(len(safe_title), 200)
        self.assertLessEqual(len(safe_body), 1500)
        self.assertNotIn("\x00", safe_title)
        self.assertNotIn("\x07", safe_title)
        self.assertNotIn("\x00", safe_body)
        self.assertNotIn("\x07", safe_body)
        self.assertNotIn("\x1b", safe_body)
        self.assertTrue(safe_body.endswith("\nRun: t3-verify"), f"Footer stripped: {safe_body[-40:]!r}")
        safe_title.encode("utf-8")
        safe_body.encode("utf-8")

        for exc in (OSError("E2BIG"), ValueError("embedded null byte")):
            with (
                mock.patch.object(t3v.shutil, "which", return_value="/usr/bin/notify-send"),
                mock.patch.object(t3v, "run_cmd", side_effect=exc),
            ):
                t3v.send_notification("FAIL", "0.1.18", results_nasty)

        fake_state_home = Path(self._tmp.name) / "xdg-state"
        fake_state_home.mkdir(parents=True, exist_ok=True)
        fake_hn_file = fake_state_home / "t3-verify" / "last-harness-notify.json"
        prov_upd = [
            t3v.CheckResult("providers", "PASS", "ok", details=[f"Updates available: codex \ud83d\x00\x07{'x' * 200_000}"])
        ]
        with (
            mock.patch.object(t3v, "HOME", Path(self._tmp.name)),
            mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(fake_state_home)}, clear=False),
            mock.patch.object(t3v, "LAST_HARNESS_NOTIFY_FILE", fake_hn_file),
            mock.patch.object(t3v.shutil, "which", return_value="/usr/bin/notify-send"),
            mock.patch.object(t3v, "run_cmd", return_value=(0, "", "")) as run_hn,
        ):
            t3v._fallback_harness_notify(prov_upd, no_state=False)
        hn_cmd = run_hn.call_args[0][0]
        self.assertLessEqual(len(hn_cmd[-1]), 1500)
        self.assertNotIn("\x00", hn_cmd[-1])
        self.assertNotIn("\x07", hn_cmd[-1])
        self.assertTrue(hn_cmd[-1].endswith("\nRun: t3 update"), f"Footer stripped: {hn_cmd[-1][-40:]!r}")
        hn_cmd[-1].encode("utf-8")
        self.assertTrue(fake_hn_file.is_file())

        # Non-object last-harness-notify.json ([]) and future notified_at in patches_check MUST NOT crash or suppress!
        fake_hn_file.write_text("[]", encoding="utf-8")
        patches_chk = fake_state_home / "t3-patches" / "last-harness-check.json"
        patches_chk.parent.mkdir(parents=True, exist_ok=True)
        future_iso = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
        patches_chk.write_text(json.dumps({"notified_sig": "x", "notified_at": future_iso}), encoding="utf-8")
        with (
            mock.patch.object(t3v, "HOME", Path(self._tmp.name)),
            mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(fake_state_home)}, clear=False),
            mock.patch.object(t3v, "LAST_HARNESS_NOTIFY_FILE", fake_hn_file),
            mock.patch.object(t3v.shutil, "which", return_value="/usr/bin/notify-send"),
            mock.patch.object(t3v, "run_cmd", return_value=(0, "", "")) as run_hn_fut,
        ):
            t3v._fallback_harness_notify(prov_upd, no_state=False)
        self.assertEqual(run_hn_fut.call_count, 1)

        fake_hn_file.unlink()
        with (
            mock.patch.object(t3v, "HOME", Path(self._tmp.name)),
            mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(fake_state_home)}, clear=False),
            mock.patch.object(t3v, "LAST_HARNESS_NOTIFY_FILE", fake_hn_file),
            mock.patch.object(t3v.shutil, "which", return_value="/usr/bin/notify-send"),
            mock.patch.object(t3v, "run_cmd", side_effect=OSError("E2BIG")),
        ):
            t3v._fallback_harness_notify(prov_upd, no_state=False)
        self.assertFalse(fake_hn_file.exists())

    def test_check_providers_malformed_usage_fields_naive_iso_and_non_ascii_digits(self) -> None:
        # 1. Non-dict usageLimits (list, str, int, bool) MUST fail cleanly without AttributeError.
        for bad_ul in (["not-a-dict"], "oops", 123, True):
            self._write_caches(target_provider="opencode", checked_offset_s=15.0)
            oc_path = self.caches_dir / "opencode.json"
            payload = json.loads(oc_path.read_text(encoding="utf-8"))
            payload["usageLimits"] = bad_ul
            oc_path.write_text(json.dumps(payload), encoding="utf-8")
            res = self._run_check_providers(now_offset_s=125.0, applied_patches=set())
            self.assertEqual(res.status, "FAIL", f"Expected clean FAIL for usageLimits={bad_ul!r}, got {res}")
            self.assertTrue(
                any("opencode: malformed usageLimits" in d for d in res.details),
                f"Unexpected details for {bad_ul!r}: {res.details}",
            )

        # 2. Non-dict unavailable (str, bool, list, int) MUST fail cleanly without AttributeError.
        for bad_unavail in ("rate limited", True, ["err"], 429):
            self._write_caches(target_provider="opencode", checked_offset_s=15.0)
            oc_path = self.caches_dir / "opencode.json"
            payload = json.loads(oc_path.read_text(encoding="utf-8"))
            payload["usageLimits"] = {
                "checkedAt": self._iso_at(15.0),
                "unavailable": bad_unavail,
                "windows": [],
            }
            oc_path.write_text(json.dumps(payload), encoding="utf-8")
            res = self._run_check_providers(now_offset_s=125.0, applied_patches=set())
            self.assertEqual(res.status, "FAIL", f"Expected clean FAIL for unavailable={bad_unavail!r}, got {res}")
            self.assertTrue(
                any("opencode: usageLimits unavailable (unknown:" in d for d in res.details),
                f"Unexpected details for {bad_unavail!r}: {res.details}",
            )

        # 3. Timezone-less ISO checkedAt (naive) MUST normalize cleanly to UTC instead of raising TypeError.
        self._write_caches(target_provider="opencode", checked_offset_s=42.2)
        oc_path = self.caches_dir / "opencode.json"
        payload = json.loads(oc_path.read_text(encoding="utf-8"))
        naive_in_boot = (self.started_at + timedelta(seconds=42.2)).replace(tzinfo=None).isoformat()
        payload["usageLimits"]["checkedAt"] = naive_in_boot
        oc_path.write_text(json.dumps(payload), encoding="utf-8")
        res_naive_warn = self._run_check_providers(now_offset_s=125.0, applied_patches=set())
        self.assertEqual(res_naive_warn.status, "WARN", f"Expected cold-start WARN for naive ISO inside window, got {res_naive_warn}")

        naive_past_boot = (self.started_at + timedelta(seconds=70.0)).replace(tzinfo=None).isoformat()
        payload["usageLimits"]["checkedAt"] = naive_past_boot
        oc_path.write_text(json.dumps(payload), encoding="utf-8")
        res_naive_fail = self._run_check_providers(now_offset_s=125.0, applied_patches=set())
        self.assertEqual(res_naive_fail.status, "FAIL", f"Expected FAIL for naive ISO past window, got {res_naive_fail}")

        # Also test naive ISO on health-probe timeout checkedAt + top-level non-dict cache JSON
        payload_health = {
            "instanceId": "opencode",
            "driver": "opencode",
            "enabled": True,
            "installed": True,
            "models": [],
            "version": "2.6.6",
            "status": "error",
            "auth": {"status": "authenticated"},
            "message": "health probe timed out",
            "checkedAt": (self.started_at + timedelta(seconds=10.0)).replace(tzinfo=None).isoformat(),
        }
        oc_path.write_text(json.dumps(payload_health), encoding="utf-8")
        res_health_naive = self._run_check_providers(now_offset_s=125.0, applied_patches=set())
        self.assertEqual(res_health_naive.status, "WARN", f"Expected WARN for naive health timeout, got {res_health_naive}")

        oc_path.write_text("[]", encoding="utf-8")
        res_nondict_root = self._run_check_providers(now_offset_s=125.0, applied_patches=set())
        self.assertEqual(res_nondict_root.status, "FAIL")
        self.assertTrue(any("malformed cache JSON" in d for d in res_nondict_root.details))

        # 4. read_server_probe_timeout_s exact JS Number() parity (snapshotProbe.ts:50-58):
        #    Valid JS numeric formats (whitespace, +/- decimal, scientific, .0, hex/oct/bin, IEEE rounding)
        #    MUST parse to 60s (capped at 20s for patched opencode usage), while non-JS / invalid /
        #    underscores / NaN / Infinity / signed hex / non-ASCII / overflow MUST fall back to default_s.
        for valid_js_60s in (
            "60000",
            " 60000 ",
            "60000\n",
            "\t+60000\r",
            "\ufeff60000",
            "6e4",
            "60000.0",
            "60000.",
            ".6e5",
            "060000",
            "0xea60",
            "0XEA60",
            "0o165140",
            "0b1110101001100000",
            "60000.0000000000000001",
        ):
            with (
                mock.patch.object(t3v, "USERDATA", self.userdata_dir),
                mock.patch.object(
                    t3v,
                    "read_runtime_probe_env",
                    return_value=({"T3CODE_OPENCODE_PROBE_TIMEOUT_MS": valid_js_60s}, "server_proc"),
                ),
                mock.patch.dict(os.environ, {}, clear=False),
            ):
                os.environ.pop("T3CODE_OPENCODE_PROBE_TIMEOUT_MS", None)
                got_h = t3v.read_server_probe_timeout_s(
                    self.runtime,
                    "opencode",
                    15.0,
                    applied_patches={"local-opencode-cold-start"},
                    probe_kind="health",
                )
                got_u = t3v.read_server_probe_timeout_s(
                    self.runtime,
                    "opencode",
                    15.0,
                    applied_patches={"local-opencode-cold-start"},
                    probe_kind="usage",
                )
            self.assertEqual(got_h, 60.0, f"Expected 60.0 health for valid JS {valid_js_60s!r}, got {got_h}")
            self.assertEqual(got_u, 20.0, f"Expected 20.0 usage for valid JS {valid_js_60s!r}, got {got_u}")

        for bad_timeout in (
            "²",
            "60000²",
            "٦٠٠٠٠",
            "-60000",
            "",
            "   \t\n  ",
            "NaN",
            "Infinity",
            "+Infinity",
            "-Infinity",
            "60_000",
            "60000.5",
            "+0xea60",
            "-0xea60",
            "0x80000000",
            "0x" + "f" * 5000,
            "6e400",
            "\u001f60000",
            "\u008560000",
            "15000",
        ):
            with (
                mock.patch.object(t3v, "USERDATA", self.userdata_dir),
                mock.patch.object(
                    t3v,
                    "read_runtime_probe_env",
                    return_value=({"T3CODE_OPENCODE_PROBE_TIMEOUT_MS": bad_timeout}, "server_proc"),
                ),
                mock.patch.dict(os.environ, {}, clear=False),
            ):
                os.environ.pop("T3CODE_OPENCODE_PROBE_TIMEOUT_MS", None)
                got = t3v.read_server_probe_timeout_s(
                    self.runtime,
                    "opencode",
                    15.0,
                    applied_patches={"local-opencode-cold-start"},
                    probe_kind="usage",
                )
            self.assertEqual(got, 15.0, f"Expected default 15.0 for invalid/non-extending {bad_timeout!r}, got {got}")

        # Upstream snapshotProbe.ts ignores values > 2_147_483_647 ms (signed 32-bit Node timer max),
        # falling back to default_s rather than clamping to max_s; values == 2_147_483_647 cap to max_s.
        for over_max in ("2147483648", "9" * 5000):
            with (
                mock.patch.object(t3v, "USERDATA", self.userdata_dir),
                mock.patch.object(
                    t3v,
                    "read_runtime_probe_env",
                    return_value=({"T3CODE_OPENCODE_PROBE_TIMEOUT_MS": over_max}, "server_proc"),
                ),
                mock.patch.dict(os.environ, {}, clear=False),
            ):
                os.environ.pop("T3CODE_OPENCODE_PROBE_TIMEOUT_MS", None)
                got_over_usage = t3v.read_server_probe_timeout_s(
                    self.runtime,
                    "opencode",
                    5.0,
                    applied_patches={"local-opencode-cold-start"},
                    probe_kind="usage",
                )
                got_over_health = t3v.read_server_probe_timeout_s(
                    self.runtime,
                    "opencode",
                    30.0,
                    applied_patches={"local-opencode-cold-start"},
                    probe_kind="health",
                )
            self.assertEqual(got_over_usage, 5.0, f"Expected default 5.0 for >int32 {over_max[:16]!r}")
            self.assertEqual(got_over_health, 30.0, f"Expected default 30.0 for >int32 {over_max[:16]!r}")

        with (
            mock.patch.object(t3v, "USERDATA", self.userdata_dir),
            mock.patch.object(
                t3v,
                "read_runtime_probe_env",
                return_value=({"T3CODE_OPENCODE_PROBE_TIMEOUT_MS": "2147483647"}, "server_proc"),
            ),
            mock.patch.dict(os.environ, {}, clear=False),
        ):
            os.environ.pop("T3CODE_OPENCODE_PROBE_TIMEOUT_MS", None)
            self.assertEqual(
                t3v.read_server_probe_timeout_s(
                    self.runtime,
                    "opencode",
                    5.0,
                    applied_patches={"local-opencode-cold-start"},
                    probe_kind="usage",
                ),
                20.0,
            )
            self.assertEqual(
                t3v.read_server_probe_timeout_s(
                    self.runtime,
                    "opencode",
                    30.0,
                    applied_patches={"local-opencode-cold-start"},
                    probe_kind="health",
                ),
                300.0,
            )

        # Patched opencode usage honors intermediate overrides (e.g. 12000ms -> 12.0s) and caps 60000ms at 20.0s.
        for raw_ms, expected_s in (("12000", 12.0), ("60000", 20.0)):
            with (
                mock.patch.object(t3v, "USERDATA", self.userdata_dir),
                mock.patch.object(
                    t3v,
                    "read_runtime_probe_env",
                    return_value=({"T3CODE_OPENCODE_PROBE_TIMEOUT_MS": raw_ms}, "server_proc"),
                ),
                mock.patch.dict(os.environ, {}, clear=False),
            ):
                os.environ.pop("T3CODE_OPENCODE_PROBE_TIMEOUT_MS", None)
                got_oc = t3v.read_server_probe_timeout_s(
                    self.runtime,
                    "opencode",
                    5.0,
                    applied_patches={"local-opencode-cold-start"},
                    probe_kind="usage",
                )
            self.assertEqual(got_oc, expected_s)

        # Authoritative running server env ({}, "server_proc") MUST NOT fall back to verifier's os.environ!
        # Non-authoritative fallback ({}, "env_config") DOES fall back to os.environ.
        with (
            mock.patch.object(t3v, "USERDATA", self.userdata_dir),
            mock.patch.dict(
                os.environ,
                {
                    "T3CODE_CLAUDE_PROBE_TIMEOUT_MS": "60000",
                    "T3CODE_OPENCODE_PROBE_TIMEOUT_MS": "60000",
                },
                clear=False,
            ),
        ):
            with mock.patch.object(t3v, "read_runtime_probe_env", return_value=({}, "server_proc")):
                self.assertEqual(
                    t3v.read_server_probe_timeout_s(self.runtime, "claudeAgent", 30.0, probe_kind="health"),
                    30.0,
                    "Authoritative server_proc env without key must ignore verifier os.environ",
                )
                self.assertEqual(
                    t3v.read_server_probe_timeout_s(
                        self.runtime,
                        "opencode",
                        5.0,
                        applied_patches={"local-opencode-cold-start"},
                        probe_kind="usage",
                    ),
                    5.0,
                )
            with mock.patch.object(t3v, "read_runtime_probe_env", return_value=({}, "env_config")):
                self.assertEqual(
                    t3v.read_server_probe_timeout_s(self.runtime, "claudeAgent", 30.0, probe_kind="health"),
                    60.0,
                    "Non-authoritative env_config fallback should still consult os.environ",
                )
                self.assertEqual(
                    t3v.read_server_probe_timeout_s(
                        self.runtime,
                        "opencode",
                        5.0,
                        applied_patches={"local-opencode-cold-start"},
                        probe_kind="usage",
                    ),
                    20.0,
                )


class TestCheckPatches(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_home = Path(self._tmp.name)
        bin_dir = self.tmp_home / ".local/bin"
        bin_dir.mkdir(parents=True)
        (bin_dir / "t3-patches").write_text("#!/bin/sh\n", encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_check_patches(self, payload: dict[str, Any], *, lock_patches: bool = False, lock_autofix: bool = False) -> Any:
        with (
            mock.patch.object(t3v, "HOME", self.tmp_home),
            mock.patch.object(t3v, "is_patches_lock_held", return_value=lock_patches),
            mock.patch.object(t3v, "is_autofix_lock_held", return_value=lock_autofix),
            mock.patch.object(t3v, "read_runtime_probe_env", return_value=({}, "env_config")),
        ):
            return t3v.check_patches(patches_status=(0, payload, ""), runtime=None)

    def _base_payload(self, *, applied: bool = True, upstream_version: str = "0.1.17-nightly.20261217.6347") -> dict[str, Any]:
        return {
            "package": "0.1.17_nightly.20261217.6347-1",
            "upstream_version": upstream_version,
            "patches": [
                {"id": "pr-50250", "enabled": True, "applied": applied},
                {"id": "local-opencode-cold-start", "enabled": True, "applied": applied},
            ],
            "parked": [],
            "active_overrides": {},
            "staged_ready": False,
            "active_sync": None,
            "active_autofix": None,
            "autofix_enabled": True,
            "latest_autofix_report": None,
            "last_error": None,
        }

    def test_legacy_payload_backwards_compatible(self) -> None:
        payload = self._base_payload(applied=False)
        payload["last_error"] = {"error": "build-server.mjs failed (rc=1)"}
        payload["latest_autofix_report"] = {
            "overall_status": "failed",
            "target_version": "0.1.17-nightly.20261217.6347",
            "report_md": "/tmp/latest.md",
        }
        res = self._run_check_patches(payload)
        self.assertEqual(res.status, "WARN")
        self.assertEqual(res.summary, "0/2 local patches applied (t3-patches sync)")
        self.assertIn("Last background rebuild error: build-server.mjs failed (rc=1)", res.details)
        self.assertIn("Last autofix run: failed on 0.1.17-nightly.20261217.6347 (report: /tmp/latest.md)", res.details)

    def test_active_infra_autofix_with_backend_phase_metadata(self) -> None:
        payload = self._base_payload(applied=False)
        payload["active_autofix"] = {
            "pid": 4242,
            "service": "t3-patches-autofix.service",
            "target_kind": "infra",
            "current_target": "infra:build-server.mjs",
            "backend": "hermes",
            "model": "deepseek-v4.1-flash",
            "phase": "healer",
            "attempt": 2,
            "chain_index": 1,
        }
        res = self._run_check_patches(payload)
        self.assertEqual(res.status, "WARN")
        self.assertEqual(res.summary, "0/2 local patches applied (infra self-healing in progress)")
        joined = "\n".join(res.details)
        self.assertIn("t3-patches-autofix.service PID 4242 running: infra:build-server.mjs via hermes/deepseek-v4.1-flash [healer attempt 2 fallback #1]", joined)

        # Also when all patches are applied but infra autofix is active
        payload_ok = self._base_payload(applied=True)
        payload_ok["active_autofix"] = payload["active_autofix"]
        res2 = self._run_check_patches(payload_ok)
        self.assertEqual(res2.status, "WARN")
        self.assertEqual(res2.summary, "2/2 applied (infra self-healing in progress)")

    def test_last_error_infra_differentiation(self) -> None:
        payload = self._base_payload(applied=False)
        payload["last_error"] = {
            "target_kind": "infra",
            "failure_kind": "infra_build_script_failure",
            "script": "build-server.mjs",
            "error": "Expected at least 2 readBuildTimeValue(...) entries",
        }
        res = self._run_check_patches(payload)
        self.assertEqual(res.status, "WARN")
        self.assertEqual(res.summary, "0/2 local patches applied (infra failure in build-server.mjs; run: t3-patches heal)")
        joined = "\n".join(res.details)
        self.assertIn("Last background rebuild error (infra: build-server.mjs): Expected at least 2", joined)
        self.assertIn("blocked by infra failure in build-server.mjs; run: t3-patches heal", joined)

    def test_current_version_infra_heal_keeps_pass_with_rich_audit_detail(self) -> None:
        payload = self._base_payload(applied=True)
        payload["latest_autofix_report"] = {
            "overall_status": "healed",
            "target_version": "0.1.17-nightly.20261217.6347",
            "target_kind": "infra",
            "infra_results": [{"id": "infra:build-server.mjs", "status": "healed"}],
            "healer_chain_used": [
                {"backend": "hermes", "model": "deepseek-v4.1-flash", "outcome": "timeout"},
                {"backend": "agy", "model": "gemini-4-neon-xhigh", "outcome": "healed"},
            ],
            "reviewer": {"backend": "claude", "model": "claude-opus-5-5", "verdict": "approved"},
            "backup_id": "20261217-030100",
            "report_md": "/tmp/latest.md",
        }
        res = self._run_check_patches(payload)
        self.assertEqual(res.status, "PASS")
        self.assertEqual(len(res.details), 1)
        line = res.details[0]
        self.assertIn("healed [infra: build-server.mjs]", line)
        self.assertIn("hermes/deepseek-v4.1-flash(timeout) -> agy/gemini-4-neon-xhigh(healed)", line)
        self.assertIn("reviewed by claude/claude-opus-5-5: approved", line)
        self.assertIn("backup: 20261217-030100", line)

    def test_stale_previous_version_failure_does_not_clutter_clean_pass(self) -> None:
        payload = self._base_payload(applied=True, upstream_version="0.1.17-nightly.20261218.6400")
        payload["latest_autofix_report"] = {
            "overall_status": "failed",
            "target_version": "0.1.17-nightly.20261217.6347",
            "report_md": "/tmp/latest.md",
        }
        res = self._run_check_patches(payload)
        self.assertEqual(res.status, "PASS")
        self.assertEqual(res.details, [])

        # Stale tamper_abort from older version also must not falsely fail a clean newer version
        payload["latest_autofix_report"]["overall_status"] = "tamper_abort"
        payload["latest_autofix_report"]["tamper_mutations"] = ["old tamper"]
        res2 = self._run_check_patches(payload)
        self.assertEqual(res2.status, "PASS")
        self.assertEqual(res2.details, [])

    def test_current_version_tamper_abort_escalates_to_warn(self) -> None:
        payload = self._base_payload(applied=True)
        payload["latest_autofix_report"] = {
            "overall_status": "tamper_abort",
            "target_version": "0.1.17-nightly.20261217.6347",
            "tamper_mutations": ["unexpected edit to PKGBUILD"],
            "report_md": "/tmp/latest.md",
        }
        res = self._run_check_patches(payload)
        self.assertEqual(res.status, "WARN")
        self.assertIn("tamper guard alert", res.summary)
        joined = "\n".join(res.details)
        self.assertIn("Autofix tamper guard alert on 0.1.17-nightly.20261217.6347: unexpected edit to PKGBUILD", joined)
        self.assertIn("Last autofix run: tamper_abort", joined)

    def test_pending_request_circuit_breaker_chain_and_disabled_rendering(self) -> None:
        payload = self._base_payload(applied=False)
        payload["autofix_enabled"] = False
        payload["pending_autofix_request"] = {
            "target_kind": "infra",
            "targets": [{"id": "infra:build-server.mjs"}],
        }
        payload["autofix_circuit_breaker"] = {
            "ok": False,
            "reason": "24h run cap reached",
            "runs_24h": 4,
            "max_runs_24h": 4,
        }
        payload["autofix_chain"] = {
            "healer": [
                {"backend": "hermes", "model": "deepseek-v4.1-flash", "enabled": True},
                {"backend": "disabled-one", "model": "skip-me", "enabled": False},
                {"backend": "agy", "model": "gemini-4-neon-xhigh", "enabled": True},
            ],
            "reviewer": ["claude/claude-opus-5-5", "codex/gpt-6.3-astra"],
        }
        res = self._run_check_patches(payload)
        self.assertEqual(res.status, "WARN")
        joined = "\n".join(res.details)
        self.assertIn("Queued autofix request (infra): infra:build-server.mjs", joined)
        self.assertIn("Autofix circuit breaker tripped: 24h run cap reached (4/4 runs/24h)", joined)
        self.assertIn("Autofix: disabled", joined)
        self.assertIn("Autofix chain: healer=hermes/deepseek-v4.1-flash -> agy/gemini-4-neon-xhigh; reviewer=claude/claude-opus-5-5 -> codex/gpt-6.3-astra", joined)
        self.assertNotIn("skip-me", joined)

    def test_mixed_target_kind_patch_counts_and_string_chain_formats(self) -> None:
        payload = self._base_payload(applied=True)
        payload["latest_autofix_report"] = {
            "overall_status": "partial_heal",
            "target_version": "0.1.17-nightly.20261217.6347",
            "target_kind": "mixed",
            "infra_targets": ["infra:extract-build-config.mjs"],
            "patch_counts": {"healed": 1, "failed": 1, "skipped": 0},
            "healer_chain_used": ["hermes(timeout)", "agy(healed)"],
            "reviewer": "codex/gpt-6.3-astra",
            "report_md": "/tmp/latest.md",
        }
        res = self._run_check_patches(payload)
        self.assertEqual(res.status, "PASS")
        self.assertEqual(len(res.details), 1)
        line = res.details[0]
        self.assertIn("partial_heal [infra: extract-build-config.mjs; patches: 1 healed, 1 failed]", line)
        self.assertIn("via hermes(timeout) -> agy(healed)", line)
        self.assertIn("reviewed by codex/gpt-6.3-astra", line)

    def test_wave4_parked_missing_id_safe_and_mixed_last_error_infra_label(self) -> None:
        payload = self._base_payload(applied=False)
        payload["parked"] = [{"reason": "conflict without id"}, {"id": "pr-50250"}, "raw-parked-id"]
        payload["last_error"] = {
            "target_kind": "mixed",
            "script": "build-server.mjs",
            "error": "mixed infra + patch conflict",
        }
        res = self._run_check_patches(payload)
        self.assertEqual(res.status, "WARN")
        self.assertIn("infra failure in build-server.mjs; run: t3-patches heal", res.summary)
        joined = "\n".join(res.details)
        self.assertIn("Parked conflicts: ?, pr-50250, raw-parked-id (run: t3-patches parked)", joined)
        self.assertIn("Last background rebuild error (infra: build-server.mjs): mixed infra + patch conflict", joined)
        self.assertIn("blocked by infra failure in build-server.mjs; run: t3-patches heal", joined)

    def test_fetch_and_check_patches_malformed_payloads_and_string_false_guards(self) -> None:
        # 1. fetch_patches_status rejects non-dict JSON cleanly.
        for bad_json in ("[]", '"hello"', "123", "null"):
            with (
                mock.patch.object(t3v, "HOME", self.tmp_home),
                mock.patch.object(t3v, "run_cmd", return_value=(0, bad_json, "")),
            ):
                rc, data, err = t3v.fetch_patches_status()
            self.assertEqual(rc, 1)
            self.assertIsNone(data)
            self.assertEqual(err, "invalid JSON: expected object")

        # 2. check_patches handles non-dict data and non-list patches/parked without crashing.
        for bad_payload in ([], "str", 42, {"patches": 123}, {"patches": {"id": "p"}}, {"patches": "bad"}, {"patches": [], "parked": 123}, {"patches": [], "parked": "abc"}):
            res = self._run_check_patches(bad_payload)  # type: ignore[arg-type]
            self.assertEqual(res.status, "WARN", f"Expected WARN for {bad_payload!r}, got {res}")
            self.assertIn("malformed", res.summary)

        # 3. String "false" for enabled/applied/staged_ready/active_sync/active_autofix & unhashable id MUST NOT
        #    crash, hide missing patches, or trigger false active/staged states.
        payload_en_str = self._base_payload(applied=True)
        payload_en_str["patches"] = [{"id": "p1", "enabled": "false", "applied": False}]
        res_en = self._run_check_patches(payload_en_str)
        self.assertEqual(res_en.status, "WARN", f"enabled='false' must WARN malformed, got {res_en}")
        self.assertIn("malformed", res_en.summary)

        payload_ap_str = self._base_payload(applied=True)
        payload_ap_str["patches"] = [{"id": "p1", "enabled": True, "applied": "false"}]
        res_ap = self._run_check_patches(payload_ap_str)
        self.assertEqual(res_ap.status, "WARN", f"applied='false' must WARN missing, got {res_ap}")
        self.assertIn("0/1 local patches applied", res_ap.summary)

        payload_flags = self._base_payload(applied=False)
        payload_flags["staged_ready"] = "false"
        payload_flags["active_sync"] = "false"
        payload_flags["active_autofix"] = "false"
        res_fl = self._run_check_patches(payload_flags)
        self.assertEqual(res_fl.status, "WARN")
        self.assertEqual(res_fl.summary, "0/2 local patches applied (t3-patches sync)")

        payload_bad_id = self._base_payload(applied=True)
        payload_bad_id["patches"].append({"id": ["unhashable"], "enabled": True, "applied": True})
        with (
            mock.patch.object(t3v, "HOME", self.tmp_home),
            mock.patch.object(t3v, "is_patches_lock_held", return_value=False),
            mock.patch.object(t3v, "is_autofix_lock_held", return_value=False),
            mock.patch.object(
                t3v, "read_runtime_probe_env", return_value=({"T3CODE_OPENCODE_PROBE_TIMEOUT_MS": "60000"}, "server_proc")
            ),
        ):
            res_uid = t3v.check_patches(patches_status=(0, payload_bad_id, ""), runtime=None)
        self.assertEqual(res_uid.status, "WARN")
        self.assertIn("malformed patch entry", res_uid.summary)

        # 4. Disabled patches with applied: null (as emitted by live t3-patches status --json) MUST PASS cleanly!
        payload_disabled_null = self._base_payload(applied=True)
        payload_disabled_null["patches"].append({"id": "pr-49642", "enabled": False, "applied": None})
        res_dis = self._run_check_patches(payload_disabled_null)
        self.assertEqual(res_dis.status, "PASS", f"Disabled patch with applied=None must PASS: {res_dis}")


class TestWave3bVerifySecurityRegressions(unittest.TestCase):
    def test_is_forbidden_live_probe_model_minimax_m3_1_substring_and_invalid(self) -> None:
        for forbidden in (
            "opencode-go/minimax-m3.1-flash",
            "opencode-go/minimax-m3.1",
            "minimax-m3.1",
            "OPENCODE-GO/MINIMAX-M3.1-FLASH",
            "minimax/minimax-m3.1-pro",
            "",
            "   ",
            None,
            123,
        ):
            self.assertTrue(
                t3v._is_forbidden_live_probe_model(forbidden),
                f"expected forbidden live probe model: {forbidden!r}",
            )

        for allowed in (
            "opencode-go/glm-5.3-flash",
            "opencode-go/qwen3.8-flash",
            "opencode-go/glm-5.3",
            "gemini-helium",
            "claude-haiku-5-5",
            "gpt-5.6-luna",
            "openai-codex/gpt-5.6-luna",
        ):
            self.assertFalse(
                t3v._is_forbidden_live_probe_model(allowed),
                f"expected allowed live probe model: {allowed!r}",
            )

    def test_run_live_probes_prefers_gemini_helium_for_antigravity(self) -> None:
        import sqlite3

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            userdata = root / ".t3/userdata"
            caches = root / ".t3/caches"
            userdata.mkdir(parents=True)
            caches.mkdir(parents=True)
            db_path = userdata / "statev2.sqlite"
            con = sqlite3.connect(db_path)
            try:
                con.execute("CREATE TABLE projection_projects (project_id TEXT, deleted_at TEXT)")
                con.execute("INSERT INTO projection_projects VALUES ('proj-1', NULL)")
                con.commit()
            finally:
                con.close()

            (caches / "antigravity.json").write_text(
                json.dumps(
                    {
                        "instanceId": "antigravity",
                        "driver": "antigravity",
                        "enabled": True,
                        "installed": True,
                        "version": "1.6.2",
                        "models": [
                            {"slug": "gemini-4-neon"},
                            {"slug": "gemini-4-carbon"},
                            {"slug": "gemini-helium"},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            invoked_cmds: list[list[str]] = []

            def fake_run_cmd(cmd: list[str], timeout: float = 20.0) -> tuple[int, str, str]:
                invoked_cmds.append(cmd)
                return 0, json.dumps({"status": "completed", "reply": "T3_AG_OK"}), ""

            with (
                mock.patch.object(t3v, "HOME", root),
                mock.patch.object(t3v, "USERDATA", userdata),
                mock.patch.object(t3v, "CACHES", caches),
                mock.patch.object(t3v, "run_cmd", side_effect=fake_run_cmd),
            ):
                res = t3v.run_live_probes()

            self.assertEqual(res.status, "WARN", f"Expected WARN with 4 missing caches, got {res}")
            self.assertIn("1/5 live probes passed (4 skipped)", res.summary)
            self.assertEqual(len(invoked_cmds), 1)
            model_idx = invoked_cmds[0].index("--model") + 1
            self.assertEqual(invoked_cmds[0][model_idx], "gemini-helium")
            self.assertIn("antigravity (gemini-helium): OK", res.details)

    def test_run_live_probes_missing_and_malformed_caches_never_return_pass(self) -> None:
        import sqlite3

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            userdata = root / ".t3/userdata"
            caches = root / ".t3/caches"
            userdata.mkdir(parents=True)
            caches.mkdir(parents=True)
            db_path = userdata / "statev2.sqlite"
            con = sqlite3.connect(db_path)
            try:
                con.execute("CREATE TABLE projection_projects (project_id TEXT, deleted_at TEXT)")
                con.execute("INSERT INTO projection_projects VALUES ('proj-1', NULL)")
                con.commit()
            finally:
                con.close()

            # 1. All 5 caches missing -> FAIL (never PASS 0/5)
            with (
                mock.patch.object(t3v, "HOME", root),
                mock.patch.object(t3v, "USERDATA", userdata),
                mock.patch.object(t3v, "CACHES", caches),
            ):
                res_empty = t3v.run_live_probes()
            self.assertEqual(res_empty.status, "FAIL", f"Expected FAIL on 0/5 caches, got {res_empty}")
            self.assertIn("0/5 live probes passed (5 skipped)", res_empty.summary)
            self.assertIn("No provider caches found to probe", res_empty.details)

            # 2. Malformed caches (corrupt JSON, non-dict, non-list models, non-dict model item) -> FAIL cleanly
            (caches / "antigravity.json").write_text("{corrupt", encoding="utf-8")
            (caches / "claudeAgent.json").write_text("[]", encoding="utf-8")
            (caches / "codex.json").write_text(
                json.dumps({"instanceId": "codex", "driver": "codex", "enabled": True, "installed": True, "version": "1.0", "models": "not-a-list"}),
                encoding="utf-8",
            )
            (caches / "opencode.json").write_text(
                json.dumps({"instanceId": "opencode", "driver": "opencode", "enabled": True, "installed": True, "version": "1.0", "models": ["not-a-dict"]}),
                encoding="utf-8",
            )
            (caches / "pi.json").write_text(
                json.dumps({"instanceId": "pi", "driver": "pi", "enabled": True, "installed": True, "version": "1.0", "models": [{"slug": "openai-codex/gpt-5.6-luna"}]}),
                encoding="utf-8",
            )

            def fake_pi_ok(cmd: list[str], timeout: float = 20.0) -> tuple[int, str, str]:
                return 0, json.dumps({"status": "completed", "reply": "T3_PI_OK"}), ""

            with (
                mock.patch.object(t3v, "HOME", root),
                mock.patch.object(t3v, "USERDATA", userdata),
                mock.patch.object(t3v, "CACHES", caches),
                mock.patch.object(t3v, "run_cmd", side_effect=fake_pi_ok),
            ):
                res_bad = t3v.run_live_probes()
            self.assertEqual(res_bad.status, "FAIL", f"Expected FAIL on malformed caches, got {res_bad}")
            joined = "\n".join(res_bad.details)
            self.assertIn("antigravity: invalid cache", joined)
            self.assertIn("claudeAgent: malformed cache", joined)
            self.assertIn("codex: malformed cache", joined)
            self.assertIn("opencode: malformed cache", joined)
            self.assertIn("pi (openai-codex/gpt-5.6-luna): OK", joined)

            # 3. All 5 caches valid & passing -> PASS 5/5
            tokens = {
                "antigravity": ("gemini-helium", "T3_AG_OK"),
                "claudeAgent": ("claude-haiku-5-5", "T3_CLAUDE_OK"),
                "codex": ("gpt-5.6-luna", "T3_CODEX_OK"),
                "opencode": ("opencode-go/glm-5.3-flash", "T3_OPENCODE_OK"),
                "pi": ("openai-codex/gpt-5.6-luna", "T3_PI_OK"),
            }
            for inst, (slug, _) in tokens.items():
                (caches / f"{inst}.json").write_text(
                    json.dumps({
                        "instanceId": inst,
                        "driver": inst,
                        "enabled": True,
                        "installed": True,
                        "version": "1.0",
                        "models": [{"slug": slug}],
                    }),
                    encoding="utf-8",
                )

            def fake_all_ok(cmd: list[str], timeout: float = 20.0) -> tuple[int, str, str]:
                prov = cmd[cmd.index("--provider") + 1]
                return 0, json.dumps({"status": "completed", "reply": tokens[prov][1]}), ""

            with (
                mock.patch.object(t3v, "HOME", root),
                mock.patch.object(t3v, "USERDATA", userdata),
                mock.patch.object(t3v, "CACHES", caches),
                mock.patch.object(t3v, "run_cmd", side_effect=fake_all_ok),
            ):
                res_all = t3v.run_live_probes()
            self.assertEqual(res_all.status, "PASS", f"Expected PASS 5/5, got {res_all}")
            self.assertEqual(res_all.summary, "5/5 live probes passed")

    def test_run_live_probes_missing_or_corrupt_sqlite_returns_clean_fail(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            userdata = root / ".t3/userdata"
            caches = root / ".t3/caches"
            userdata.mkdir(parents=True)
            caches.mkdir(parents=True)

            # 1. Missing statev2.sqlite -> clean FAIL (no unhandled sqlite3.OperationalError)
            with (
                mock.patch.object(t3v, "HOME", root),
                mock.patch.object(t3v, "USERDATA", userdata),
                mock.patch.object(t3v, "CACHES", caches),
            ):
                res_missing = t3v.run_live_probes()
            self.assertEqual(res_missing.status, "FAIL")
            self.assertIn("Database not found", res_missing.summary)

            # 2. Corrupt / unreadable statev2.sqlite -> clean FAIL (no crash)
            (userdata / "statev2.sqlite").write_bytes(b"not a valid sqlite database")
            with (
                mock.patch.object(t3v, "HOME", root),
                mock.patch.object(t3v, "USERDATA", userdata),
                mock.patch.object(t3v, "CACHES", caches),
            ):
                res_corrupt = t3v.run_live_probes()
            self.assertEqual(res_corrupt.status, "FAIL")
            self.assertIn("Could not query", res_corrupt.summary)

    def test_is_t3_patches_flock_held_uses_lock_sh_and_o_rdonly(self) -> None:
        import fcntl

        with tempfile.TemporaryDirectory() as td:
            state_home = Path(td)
            patches_dir = state_home / "t3-patches"
            patches_dir.mkdir(parents=True)
            lock_file = patches_dir / "run.lock"

            with mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(state_home)}):
                # 1. Missing lockfile -> False
                self.assertFalse(t3v._is_t3_patches_flock_held("run.lock"))

                # 2. Unlocked 0o444 read-only lockfile -> False (proves O_RDONLY)
                lock_file.write_text('{"pid": 1234}\n', encoding="utf-8")
                os.chmod(lock_file, 0o444)
                self.assertFalse(t3v._is_t3_patches_flock_held("run.lock"))

                # 3. Concurrent LOCK_SH holder does NOT contend -> False
                fd_sh = os.open(str(lock_file), os.O_RDONLY)
                try:
                    fcntl.flock(fd_sh, fcntl.LOCK_SH | fcntl.LOCK_NB)
                    self.assertFalse(t3v._is_t3_patches_flock_held("run.lock"))
                finally:
                    fcntl.flock(fd_sh, fcntl.LOCK_UN)
                    os.close(fd_sh)

                # 4. Active LOCK_EX holder IS detected -> True, then False after unlock
                os.chmod(lock_file, 0o644)
                fd_ex = os.open(str(lock_file), os.O_RDWR)
                try:
                    fcntl.flock(fd_ex, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    os.chmod(lock_file, 0o444)
                    self.assertTrue(t3v._is_t3_patches_flock_held("run.lock"))
                finally:
                    fcntl.flock(fd_ex, fcntl.LOCK_UN)
                    os.close(fd_ex)
                    os.chmod(lock_file, 0o644)

                self.assertFalse(t3v._is_t3_patches_flock_held("run.lock"))

    def test_no_state_rejects_on_update_and_fix(self) -> None:
        for flag, expected_msg in (
            ("--on-update", "--no-state cannot be combined with --on-update"),
            ("--fix", "--no-state cannot be combined with --fix"),
        ):
            stderr_buf = io.StringIO()
            with (
                mock.patch.object(sys, "argv", ["t3-verify", "--no-state", flag]),
                mock.patch.object(sys, "stderr", stderr_buf),
            ):
                with self.assertRaises(SystemExit) as cm:
                    t3v.main()
            self.assertEqual(cm.exception.code, 2)
            self.assertIn(expected_msg, stderr_buf.getvalue())


class TestAtomicStateWrites(unittest.TestCase):
    def test_write_text_atomic_fsyncs_preserves_mode_and_cleans_up_on_error(self) -> None:
        import stat

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            target = root / "nested" / "state.json"

            # 1. Creates missing parent dirs, defaults mode to 0o644, fsyncs both file and parent dir.
            with mock.patch("os.fsync", wraps=os.fsync) as fsync_spy:
                t3v._write_text_atomic(target, '{"ok": true}\n')
            self.assertEqual(target.read_text(encoding="utf-8"), '{"ok": true}\n')
            self.assertEqual(stat.S_IMODE(os.stat(target).st_mode), 0o644)
            self.assertGreaterEqual(fsync_spy.call_count, 2)
            self.assertEqual([p.name for p in target.parent.iterdir()], ["state.json"])

            # 2. Preserves existing custom permissions (e.g. 0o600) when mode is omitted.
            os.chmod(target, 0o600)
            t3v._write_text_atomic(target, '{"ok": 2}\n')
            self.assertEqual(target.read_text(encoding="utf-8"), '{"ok": 2}\n')
            self.assertEqual(stat.S_IMODE(os.stat(target).st_mode), 0o600)

            # 3. Explicit mode override (e.g. 0o640) and fsync_file=False skip fsync.
            with mock.patch("os.fsync", wraps=os.fsync) as fsync_spy:
                t3v._write_text_atomic(target, '{"ok": 3}\n', fsync_file=False, mode=0o640)
            self.assertEqual(fsync_spy.call_count, 0)
            self.assertEqual(stat.S_IMODE(os.stat(target).st_mode), 0o640)

            # 4. Failure during os.replace cleans up temporary file and leaves original untouched.
            with mock.patch("os.replace", side_effect=OSError("simulated replace failure")):
                with self.assertRaises(OSError):
                    t3v._write_text_atomic(target, '{"corrupt": true}\n')
            self.assertEqual(target.read_text(encoding="utf-8"), '{"ok": 3}\n')
            self.assertEqual([p.name for p in target.parent.iterdir()], ["state.json"])

    def test_write_text_atomic_fchmod_before_fsync_and_fsync_dir_eio_propagation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            target = root / "state.json"

            # 1. Verify os.fchmod is called BEFORE file os.fsync, which precedes os.replace and dir os.fsync.
            call_order: list[str] = []
            real_fchmod = os.fchmod
            real_fsync = os.fsync
            real_replace = os.replace

            def record_fchmod(fd: int, mode: int) -> None:
                call_order.append("fchmod")
                real_fchmod(fd, mode)

            def record_fsync(fd: int) -> None:
                call_order.append("fsync")
                real_fsync(fd)

            def record_replace(src: Any, dst: Any) -> None:
                call_order.append("replace")
                real_replace(src, dst)

            with (
                mock.patch("os.fchmod", side_effect=record_fchmod),
                mock.patch("os.fsync", side_effect=record_fsync),
                mock.patch("os.replace", side_effect=record_replace),
            ):
                t3v._write_text_atomic(target, '{"ordered": true}\n', mode=0o600)
            self.assertEqual(call_order, ["fchmod", "fsync", "replace", "fsync"])

            # 2. _fsync_dir suppresses unsupported-op / permission errnos cleanly.
            ignored = [
                errno.EINVAL,
                errno.EBADF,
                errno.EROFS,
                errno.EPERM,
                errno.EACCES,
            ]
            for attr in ("ENOTSUP", "EOPNOTSUPP"):
                val = getattr(errno, attr, None)
                if val is not None and val not in ignored:
                    ignored.append(val)
            for err_code in ignored:
                with mock.patch("os.fsync", side_effect=OSError(err_code, "unsupported")):
                    t3v._fsync_dir(root)

            # 3. _fsync_dir and _write_text_atomic propagate fatal I/O / space errors.
            for fatal_code in (errno.EIO, errno.ENOSPC, errno.EDQUOT):
                with mock.patch("os.fsync", side_effect=OSError(fatal_code, "fatal dir fsync")):
                    with self.assertRaises(OSError) as cm:
                        t3v._fsync_dir(root)
                self.assertEqual(cm.exception.errno, fatal_code)

                fsync_calls = 0

                def fail_on_dir_fsync(fd: int, code: int = fatal_code) -> None:
                    nonlocal fsync_calls
                    fsync_calls += 1
                    if fsync_calls == 2:
                        raise OSError(code, "fatal dir fsync")
                    real_fsync(fd)

                with mock.patch("os.fsync", side_effect=fail_on_dir_fsync):
                    with self.assertRaises(OSError) as cm2:
                        t3v._write_text_atomic(target, f'{{"fatal": {fatal_code}}}\n')
                self.assertEqual(cm2.exception.errno, fatal_code)

    def test_format_report_and_write_text_atomic_sanitize_lone_surrogates(self) -> None:
        results = [
            t3v.CheckResult(
                "traces",
                "WARN",
                "1 span with truncated emoji \ud83d ok \U0001f680",
                details=["detail lone high \ud83d and low \udc00 tail"],
                fixed=["fixed lone \ud83d\ud83d"],
            )
        ]
        for color in (False, True):
            report = t3v.format_report(
                results,
                "WARN",
                "t3code-\ud83d",
                "0.1.18-\udc00",
                "0.1.18-ok",
                color=color,
            )
            encoded = report.encode("utf-8")
            self.assertIn(b"\xef\xbf\xbd", encoded)
            self.assertIn("🚀", report)
            self.assertFalse(any(0xD800 <= ord(ch) <= 0xDFFF for ch in report))
            # Writing to a strict UTF-8 stream (simulating stdout print at t3-verify:4184) must not raise.
            buf = io.TextIOWrapper(io.BytesIO(), encoding="utf-8", errors="strict")
            buf.write(report)
            buf.flush()
            self.assertEqual(buf.detach().getvalue(), encoded)

        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "last-report.txt"
            # Direct _write_text_atomic call with raw lone surrogates must sanitize instead of raising UnicodeEncodeError.
            t3v._write_text_atomic(target, "before \ud83d middle \udc00 rocket 🚀\n")
            written = target.read_text(encoding="utf-8")
            self.assertEqual(written, "before \ufffd middle \ufffd rocket 🚀\n")


class TestCheckIntegrationsSkillsMigration(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.userdata = self.home / ".t3/userdata"
        self.gemini_cfg = self.home / ".gemini/config"
        self.plugin_dir = self.gemini_cfg / "plugins/hermes-self-improvement"
        self.skills_target = self.gemini_cfg / "skills"

        self.skills_target.mkdir(parents=True)
        (self.plugin_dir / "rules").mkdir(parents=True)
        (self.plugin_dir / "rules/AGENTS.md").write_text("# rules\n", encoding="utf-8")
        (self.gemini_cfg / "hooks.json").write_text("{}\n", encoding="utf-8")
        (self.gemini_cfg / "mcp_config.json").write_text("{}\n", encoding="utf-8")

        # Set up healthy cross-harness wiring so check_integrations isolates Antigravity skills checks.
        rules_target = self.plugin_dir / "rules/AGENTS.md"
        for rel in (
            ".claude/CLAUDE.md",
            ".codex/AGENTS.md",
            ".config/opencode/AGENTS.md",
            ".pi/agent/AGENTS.md",
        ):
            p = self.home / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.symlink_to(rules_target)
        for rel in (
            ".config/opencode/plugins/hermes-self-improvement.js",
            ".pi/agent/extensions/hermes-self-improvement.ts",
        ):
            p = self.home / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("// ok\n", encoding="utf-8")
        hook_stub = '{"hooks": ["hook_claude_codex_session_start.py", "hook_claude_codex_stop_review.py"]}\n'
        (self.home / ".claude/settings.json").write_text(hook_stub, encoding="utf-8")
        (self.home / ".codex/hooks.json").write_text(hook_stub, encoding="utf-8")
        env_conf = self.home / ".config/environment.d/50-t3code-probes.conf"
        env_conf.parent.mkdir(parents=True, exist_ok=True)
        env_conf.write_text(
            "\n".join(f"{k}=60000" for k in t3v.ALL_PROBE_ENV_KEYS)
            + "\nT3CODE_DESKTOP_LAUNCHER_PATH=/usr/bin/t3code-nightly\n",
            encoding="utf-8",
        )
        fish_conf = self.home / ".config/fish/conf.d/t3code-probes.fish"
        fish_conf.parent.mkdir(parents=True, exist_ok=True)
        fish_conf.write_text(
            "\n".join(f"set -gx {k} 60000" for k in t3v.ALL_PROBE_ENV_KEYS)
            + "\nset -gx T3CODE_DESKTOP_LAUNCHER_PATH /usr/bin/t3code-nightly\n",
            encoding="utf-8",
        )

        # Antigravity profile with healthy non-skills links + enabled plugin
        self.prof = self.userdata / "providers/antigravity/profhash1234"
        self.cfg_dir = self.prof / "config"
        self.cfg_dir.mkdir(parents=True)
        (self.cfg_dir / "plugins").symlink_to(self.gemini_cfg / "plugins")
        (self.cfg_dir / "hooks.json").symlink_to(self.gemini_cfg / "hooks.json")
        (self.cfg_dir / "mcp_config.json").symlink_to(self.gemini_cfg / "mcp_config.json")
        (self.cfg_dir / "config.json").write_text(
            json.dumps({"plugins": {"hermes-self-improvement": {"enabled": True}}}) + "\n",
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_check(self, *, do_fix: bool = False) -> Any:
        with (
            mock.patch.object(t3v, "HOME", self.home),
            mock.patch.object(t3v, "USERDATA", self.userdata),
            mock.patch.object(t3v, "CACHES", self.home / ".t3/caches"),
            mock.patch.object(t3v, "GEMINI_CONFIG", self.gemini_cfg),
            mock.patch.object(t3v, "PLUGIN_DIR", self.plugin_dir),
            mock.patch.object(t3v, "read_probe_env_assignments", return_value=[]),
        ):
            return t3v.check_integrations(do_fix=do_fix, pkg_name="t3code-nightly-bin")

    def test_skills_json_regular_file_passes_without_legacy_symlink(self) -> None:
        skills_json = self.cfg_dir / "skills.json"
        for raw_entry in (
            str(self.skills_target),
            "~/.gemini/config/skills",
            os.path.relpath(self.skills_target, self.cfg_dir),
        ):
            skills_json.write_text(
                json.dumps({"entries": [{"path": raw_entry}]}, separators=(",", ":")) + "\n",
                encoding="utf-8",
            )
            res = self._run_check(do_fix=False)
            self.assertEqual(res.status, "PASS", f"Expected PASS for {raw_entry!r}, got {res}")
            self.assertFalse((self.cfg_dir / "skills").exists())
            self.assertFalse((self.cfg_dir / "skills").is_symlink())

    def test_legacy_skills_symlink_backwards_compatible_when_skills_json_absent(self) -> None:
        (self.cfg_dir / "skills").symlink_to(self.skills_target)
        res = self._run_check(do_fix=False)
        self.assertEqual(res.status, "PASS", f"Expected PASS, got {res}")

    def test_missing_skills_wiring_fails_and_fix_writes_skills_json_never_recreating_symlink(self) -> None:
        import stat

        # 1. Missing both skills.json and legacy symlink -> FAIL without --fix
        res_fail = self._run_check(do_fix=False)
        self.assertEqual(res_fail.status, "FAIL")
        self.assertTrue(any("missing skills config" in d for d in res_fail.details))

        # 2. --fix writes 0600 skills.json and NEVER creates config/skills symlink
        res_fix = self._run_check(do_fix=True)
        self.assertEqual(res_fix.status, "PASS", f"Expected PASS after fix, got {res_fix}")
        skills_json = self.cfg_dir / "skills.json"
        self.assertTrue(skills_json.is_file() and not skills_json.is_symlink())
        self.assertEqual(stat.S_IMODE(os.stat(skills_json).st_mode), 0o600)
        self.assertEqual(
            json.loads(skills_json.read_text(encoding="utf-8")),
            {"entries": [{"path": str(self.skills_target)}]},
        )
        self.assertFalse((self.cfg_dir / "skills").exists())
        self.assertFalse((self.cfg_dir / "skills").is_symlink())

        # 3. Broken/dangling legacy config/skills symlink + missing skills.json:
        #    --fix writes skills.json and removes dangling symlink (never recreates it).
        skills_json.unlink()
        dangling = self.cfg_dir / "skills"
        dangling.symlink_to(self.home / "does-not-exist")
        self.assertEqual(self._run_check(do_fix=False).status, "FAIL")
        res_fix2 = self._run_check(do_fix=True)
        self.assertEqual(res_fix2.status, "PASS", f"Expected PASS, got {res_fix2}")
        self.assertFalse(dangling.is_symlink())
        self.assertTrue(skills_json.is_file())
        self.assertTrue(any("Removed dangling legacy link" in f for f in res_fix2.fixed))

    def test_skills_json_missing_entry_fails_and_fix_preserves_existing_entries_and_mode(self) -> None:
        import stat

        skills_json = self.cfg_dir / "skills.json"
        initial = {
            "inherits": [{"path": str(self.home / "base-skills.json")}],
            "entries": [{"path": str(self.home / "custom-skills")}],
        }
        skills_json.write_text(json.dumps(initial) + "\n", encoding="utf-8")
        os.chmod(skills_json, 0o640)

        res_fail = self._run_check(do_fix=False)
        self.assertEqual(res_fail.status, "FAIL")
        self.assertTrue(any("missing entry" in d for d in res_fail.details))

        res_fix = self._run_check(do_fix=True)
        self.assertEqual(res_fix.status, "PASS", f"Expected PASS, got {res_fix}")
        updated = json.loads(skills_json.read_text(encoding="utf-8"))
        self.assertEqual(updated["inherits"], initial["inherits"])
        self.assertEqual(
            updated["entries"],
            [
                {"path": str(self.skills_target)},
                {"path": str(self.home / "custom-skills")},
            ],
        )
        self.assertEqual(stat.S_IMODE(os.stat(skills_json).st_mode), 0o640)
        self.assertFalse((self.cfg_dir / "skills").is_symlink())

    def test_skills_json_negative_security_and_malformed_cases_fail_closed_even_under_fix(self) -> None:
        skills_json = self.cfg_dir / "skills.json"

        # 1. Symlinked skills.json (even pointing to valid JSON) -> FAIL closed (O_NOFOLLOW)
        real_external = self.home / "external-skills.json"
        real_external.write_text(
            json.dumps({"entries": [{"path": str(self.skills_target)}]}) + "\n",
            encoding="utf-8",
        )
        skills_json.symlink_to(real_external)
        for do_fix in (False, True):
            res = self._run_check(do_fix=do_fix)
            self.assertEqual(res.status, "FAIL", f"Symlink skills.json must fail (do_fix={do_fix})")
            self.assertTrue(any("symlink" in d for d in res.details))
            self.assertTrue(skills_json.is_symlink())
        skills_json.unlink()

        # 2. Directory at skills.json -> FAIL closed
        skills_json.mkdir()
        for do_fix in (False, True):
            res = self._run_check(do_fix=do_fix)
            self.assertEqual(res.status, "FAIL")
            self.assertTrue(any("non_regular" in d for d in res.details))
        skills_json.rmdir()

        # 3. Invalid UTF-8, NUL bytes, corrupt JSON, oversized, malformed schema -> ALL FAIL closed
        bad_payloads: list[tuple[bytes, str]] = [
            (b"\xff\xfeinvalid-utf8", "error"),
            (b'{"entries":[]}\x00', "error"),
            (b"{not-valid-json", "error"),
            (b'["not-an-object"]', "malformed"),
            (b'{"entries":"not-a-list"}', "malformed"),
        ]
        for raw, expected_substr in bad_payloads:
            skills_json.write_bytes(raw)
            for do_fix in (False, True):
                res = self._run_check(do_fix=do_fix)
                self.assertEqual(res.status, "FAIL", f"Expected FAIL for {raw!r} (do_fix={do_fix})")
                self.assertTrue(
                    any(expected_substr in d for d in res.details),
                    f"Expected {expected_substr!r} in {res.details}",
                )
                self.assertEqual(skills_json.read_bytes(), raw)

        # Oversized file (> _SKILLS_JSON_MAX_BYTES)
        skills_json.write_bytes(b" " * (t3v._SKILLS_JSON_MAX_BYTES + 16))
        for do_fix in (False, True):
            res = self._run_check(do_fix=do_fix)
            self.assertEqual(res.status, "FAIL")
            self.assertTrue(any("too_large" in d for d in res.details))
        skills_json.unlink()

        # 4. Symlinked config/ directory -> FAIL closed
        real_cfg = self.home / "real-cfg-dir"
        real_cfg.mkdir()
        (real_cfg / "plugins").symlink_to(self.gemini_cfg / "plugins")
        (real_cfg / "hooks.json").symlink_to(self.gemini_cfg / "hooks.json")
        (real_cfg / "mcp_config.json").symlink_to(self.gemini_cfg / "mcp_config.json")
        (real_cfg / "skills.json").write_text(
            json.dumps({"entries": [{"path": str(self.skills_target)}]}) + "\n",
            encoding="utf-8",
        )
        sym_prof = self.userdata / "providers/antigravity/symprof"
        sym_prof.mkdir(parents=True)
        (sym_prof / "config").symlink_to(real_cfg)
        # Ensure main profile passes so only symprof fails
        skills_json.write_text(
            json.dumps({"entries": [{"path": str(self.skills_target)}]}) + "\n",
            encoding="utf-8",
        )
        for do_fix in (False, True):
            res = self._run_check(do_fix=do_fix)
            self.assertEqual(res.status, "FAIL")
            self.assertTrue(any("(symlink)" in d and "refusing symlink" in d for d in res.details))

    def test_ancestor_profile_and_provider_symlinks_rejected_fail_closed(self) -> None:
        # Ensure legitimate profile passes first
        (self.cfg_dir / "skills.json").write_text(
            json.dumps({"entries": [{"path": str(self.skills_target)}]}) + "\n",
            encoding="utf-8",
        )
        self.assertEqual(self._run_check(do_fix=False).status, "PASS")

        # 1. Symlinked profile directory pointing outside (evilprofile -> external/dir) -> FAIL closed even under --fix
        ext_prof = self.home / "external-evil-prof"
        (ext_prof / "config").mkdir(parents=True)
        evil_link = self.userdata / "providers/antigravity/evilprofile"
        evil_link.symlink_to(ext_prof)
        for do_fix in (False, True):
            res = self._run_check(do_fix=do_fix)
            self.assertEqual(res.status, "FAIL", f"Symlinked profile must fail (do_fix={do_fix})")
            self.assertTrue(any("profile dir is a symlink" in d for d in res.details))
            self.assertFalse((ext_prof / "config/skills.json").exists())
        evil_link.unlink()

        # 2. Symlinked providers/antigravity ancestor dir -> FAIL closed
        real_ag = self.userdata / "providers/antigravity"
        moved_ag = self.home / "moved-antigravity"
        real_ag.rename(moved_ag)
        real_ag.symlink_to(moved_ag)
        for do_fix in (False, True):
            res = self._run_check(do_fix=do_fix)
            self.assertEqual(res.status, "FAIL")
            self.assertTrue(any("unsafe/unreadable root (symlink)" in d for d in res.details))

    def test_rmw_concurrent_create_and_modify_merge_instead_of_clobber(self) -> None:
        skills_json = self.cfg_dir / "skills.json"

        # 1. Missing-file --fix branch: concurrent writer creates skills.json before os.link -> FileExistsError -> re-reads & merges!
        real_link = os.link
        raced_once = False

        def race_on_link(src: str, dst: str, *args: Any, **kwargs: Any) -> None:
            nonlocal raced_once
            if not raced_once and dst == "skills.json":
                raced_once = True
                skills_json.write_text(
                    json.dumps({"entries": [{"path": str(self.home / "concurrent-dir")}]}, separators=(",", ":")) + "\n",
                    encoding="utf-8",
                )
            return real_link(src, dst, *args, **kwargs)

        with mock.patch("os.link", side_effect=race_on_link):
            res = self._run_check(do_fix=True)
        self.assertEqual(res.status, "PASS", f"Expected merge PASS after concurrent create, got {res}")
        merged = json.loads(skills_json.read_text(encoding="utf-8"))
        self.assertEqual(
            merged["entries"],
            [{"path": str(self.skills_target)}, {"path": str(self.home / "concurrent-dir")}],
        )

        # 2. Modify --fix branch: concurrent update changes fingerprint before replace -> retries and preserves new entry!
        skills_json.write_text(
            json.dumps({"entries": [{"path": str(self.home / "dir-a")}]}, separators=(",", ":")) + "\n",
            encoding="utf-8",
        )
        real_lstat = os.lstat
        lstat_raced = False

        def race_on_lstat(path: Any, *args: Any, **kwargs: Any) -> Any:
            nonlocal lstat_raced
            if not lstat_raced and path == "skills.json" and kwargs.get("dir_fd") is not None:
                lstat_raced = True
                skills_json.write_text(
                    json.dumps(
                        {"entries": [{"path": str(self.home / "dir-a")}, {"path": str(self.home / "dir-b")}]},
                        separators=(",", ":"),
                    ) + "\n",
                    encoding="utf-8",
                )
            return real_lstat(path, *args, **kwargs)

        with mock.patch("os.lstat", side_effect=race_on_lstat):
            res2 = self._run_check(do_fix=True)
        self.assertEqual(res2.status, "PASS", f"Expected retry merge PASS, got {res2}")
        merged2 = json.loads(skills_json.read_text(encoding="utf-8"))
        self.assertEqual(
            merged2["entries"],
            [
                {"path": str(self.skills_target)},
                {"path": str(self.home / "dir-a")},
                {"path": str(self.home / "dir-b")},
            ],
        )

        # 3. Persistent concurrent racing (>2 retries) fails cleanly without clobbering
        skills_json.write_text(
            json.dumps({"entries": [{"path": str(self.home / "dir-x")}]}, separators=(",", ":")) + "\n",
            encoding="utf-8",
        )
        with mock.patch.object(t3v, "_write_json_atomic_dirfd", side_effect=t3v._ConcurrentFileChange("racing")):
            res3 = self._run_check(do_fix=True)
        self.assertEqual(res3.status, "FAIL")
        self.assertTrue(any("changed concurrently" in d for d in res3.details))

    def test_malformed_entries_strict_json_tilde_escape_legacy_symlink_and_adjacent_crashes(self) -> None:
        skills_json = self.cfg_dir / "skills.json"

        # Item 3: Malformed entry alongside a valid target entry MUST fail closed even under --fix!
        malformed_entries_cases = [
            [{"path": str(self.skills_target)}, "not-a-dict"],
            [{"path": str(self.skills_target)}, None],
            [{"path": str(self.skills_target)}, {}],
            [{"path": str(self.skills_target)}, {"path": 123}],
            [{"path": str(self.skills_target)}, {"path": ""}],
            [{"path": str(self.skills_target)}, {"path": "   "}],
            [{"path": str(self.skills_target)}, {"path": "/ok\x00bad"}],
        ]
        for bad_entries in malformed_entries_cases:
            raw = (json.dumps({"entries": bad_entries}) + "\n").encode("utf-8")
            skills_json.write_bytes(raw)
            for do_fix in (False, True):
                res = self._run_check(do_fix=do_fix)
                self.assertEqual(res.status, "FAIL", f"Expected FAIL for {bad_entries!r} (do_fix={do_fix})")
                self.assertTrue(any("malformed" in d for d in res.details))
                self.assertEqual(skills_json.read_bytes(), raw)

        # Surrogate character in JSON string (escaped \ud800) -> FAIL closed even under --fix
        surrogate_raw = (
            '{"entries":[{"path":'
            + json.dumps(str(self.skills_target))
            + '},{"path":"/tmp/bad\\ud800path"}]}\n'
        ).encode("utf-8")
        skills_json.write_bytes(surrogate_raw)
        for do_fix in (False, True):
            res = self._run_check(do_fix=do_fix)
            self.assertEqual(res.status, "FAIL")
            self.assertTrue(any("malformed" in d for d in res.details))
            self.assertEqual(skills_json.read_bytes(), surrogate_raw)

        # Item 4: Non-strict JSON (NaN / Infinity / -Infinity) -> FAIL closed even under --fix
        for const in ("NaN", "Infinity", "-Infinity"):
            raw = f'{{"entries":[{{"path":{json.dumps(str(self.skills_target))}}}],"extra":{const}}}\n'.encode("utf-8")
            skills_json.write_bytes(raw)
            for do_fix in (False, True):
                res = self._run_check(do_fix=do_fix)
                self.assertEqual(res.status, "FAIL", f"Expected FAIL on {const}")
                self.assertTrue(any("non-standard JSON constant" in d for d in res.details))
                self.assertEqual(skills_json.read_bytes(), raw)

        # Item 6: ~//absolute path escape MUST NOT match skills_target
        tilde_escape = "~//" + str(self.skills_target).lstrip("/")
        skills_json.write_text(json.dumps({"entries": [{"path": tilde_escape}]}) + "\n", encoding="utf-8")
        res_tilde = self._run_check(do_fix=False)
        self.assertEqual(res_tilde.status, "FAIL", f"~// escape must NOT pass: {res_tilde}")

        # Item 5: Valid skills.json + dangling / wrong-target legacy config/skills symlink + OSError propagation
        skills_json.write_text(json.dumps({"entries": [{"path": str(self.skills_target)}]}) + "\n", encoding="utf-8")
        legacy = self.cfg_dir / "skills"
        legacy.symlink_to(self.home / "nonexistent-target")
        res_dang = self._run_check(do_fix=False)
        self.assertEqual(res_dang.status, "FAIL")
        self.assertTrue(any("dangling legacy link" in d for d in res_dang.details))

        # OSError during dangling unlink MUST propagate as FAIL (never silently swallowed)
        with mock.patch("os.unlink", side_effect=PermissionError("denied")):
            res_unlink_err = self._run_check(do_fix=True)
        self.assertEqual(res_unlink_err.status, "FAIL")
        self.assertTrue(any("Could not remove dangling legacy link" in d for d in res_unlink_err.details))
        self.assertTrue(legacy.is_symlink())

        # Normal --fix removes dangling legacy symlink cleanly
        res_dang_fix = self._run_check(do_fix=True)
        self.assertEqual(res_dang_fix.status, "PASS", f"Expected PASS, got {res_dang_fix}")
        self.assertFalse(legacy.is_symlink())

        # Wrong-target live legacy symlink -> flagged FAIL under both do_fix=False and do_fix=True (never deleted/recreated)
        other_dir = self.home / "other-skills-dir"
        other_dir.mkdir()
        legacy.symlink_to(other_dir)
        for do_fix in (False, True):
            res_wrong = self._run_check(do_fix=do_fix)
            self.assertEqual(res_wrong.status, "FAIL")
            self.assertTrue(any("wrong-target legacy link" in d for d in res_wrong.details))
            self.assertEqual(os.readlink(legacy), str(other_dir))
        legacy.unlink()

        # Item 7: Adjacent check_integrations crash paths (non-dict plugins/hsi, write OSError, real dir rule link)
        cfg_json = self.cfg_dir / "config.json"
        for bad_cfg in ({"plugins": ["not-a-dict"]}, {"plugins": {"hermes-self-improvement": "not-a-dict"}}):
            cfg_json.write_text(json.dumps(bad_cfg) + "\n", encoding="utf-8")
            for do_fix in (False, True):
                res_cfg = self._run_check(do_fix=do_fix)
                self.assertEqual(res_cfg.status, "FAIL", f"Expected clean FAIL for {bad_cfg!r}")

        # Write OSError when re-enabling plugin -> clean FAIL (no exception)
        cfg_json.write_text(json.dumps({"plugins": {"hermes-self-improvement": {"enabled": False}}}) + "\n", encoding="utf-8")
        with mock.patch.object(t3v, "_write_json_atomic_dirfd", side_effect=PermissionError("ro")):
            res_ro = self._run_check(do_fix=True)
        self.assertEqual(res_ro.status, "FAIL")
        self.assertTrue(any("Could not update" in d for d in res_ro.details))
        cfg_json.write_text(json.dumps({"plugins": {"hermes-self-improvement": {"enabled": True}}}) + "\n", encoding="utf-8")

        # Real directory at ~/.claude/CLAUDE.md under --fix -> clean FAIL (no FileExistsError)
        claude_md = self.home / ".claude/CLAUDE.md"
        claude_md.unlink()
        claude_md.mkdir()
        res_dir = self._run_check(do_fix=True)
        self.assertEqual(res_dir.status, "FAIL")
        self.assertTrue(any("Cannot auto-relink real directory" in d for d in res_dir.details))

    def test_inaccessible_parent_legacy_symlink_and_nonempty_config_files_preserved_under_fix(self) -> None:
        skills_json = self.cfg_dir / "skills.json"
        skills_json.write_text(json.dumps({"entries": [{"path": str(self.skills_target)}]}) + "\n", encoding="utf-8")

        # 1. Must-fix #1: Live symlink whose parent directory is chmod 000 (EACCES) -> FAIL ("error"), NEVER deleted under --fix!
        locked_parent = self.home / "locked-parent"
        locked_target = locked_parent / "custom-skills"
        locked_target.mkdir(parents=True)
        legacy = self.cfg_dir / "skills"
        legacy.symlink_to(locked_target)
        os.chmod(locked_parent, 0o000)
        try:
            for do_fix in (False, True):
                res_eacces = self._run_check(do_fix=do_fix)
                self.assertEqual(res_eacces.status, "FAIL", f"EACCES legacy link must fail closed (do_fix={do_fix})")
                self.assertTrue(any("Cannot inspect legacy" in d for d in res_eacces.details), f"Got: {res_eacces}")
                self.assertTrue(legacy.is_symlink(), "Live symlink under inaccessible parent must NEVER be deleted!")
        finally:
            os.chmod(locked_parent, 0o700)
        legacy.unlink()

        # 2. Low #5: Dangling unlink FileNotFoundError race -> clean PASS (already gone)
        legacy.symlink_to(self.home / "gone-target")
        with mock.patch("os.unlink", side_effect=FileNotFoundError("already gone")):
            res_race = self._run_check(do_fix=True)
        self.assertEqual(res_race.status, "PASS", f"FileNotFoundError unlink race should PASS, got {res_race}")
        legacy.unlink()

        # 3. ALL regular files (non-empty, whitespace-only, AND 0-byte) for mcp_config.json / hooks.json
        #    MUST be refused under --fix (no O_TRUNC concurrent-save data loss).
        for cfg_name in ("mcp_config.json", "hooks.json"):
            p = self.cfg_dir / cfg_name
            p.unlink()
            for content in ('{"custom": true}\n', "  \n", ""):
                p.write_text(content, encoding="utf-8")
                res_reg = self._run_check(do_fix=True)
                self.assertEqual(res_reg.status, "FAIL", f"Regular {cfg_name} ({content!r}) must fail closed under --fix")
                self.assertTrue(any("Refusing to overwrite regular file" in d for d in res_reg.details))
                self.assertFalse(p.is_symlink())
                self.assertEqual(p.read_text(encoding="utf-8"), content)
            # Restore symlink for subsequent sub-checks
            p.unlink()
            p.symlink_to(self.gemini_cfg / cfg_name)

        # 4. Low #6: Missing Antigravity profile root returns WARN when provider cache shows enabled+installed, PASS when absent/disabled
        import shutil

        shutil.rmtree(self.userdata / "providers/antigravity")
        self.assertEqual(self._run_check(do_fix=False).status, "PASS")
        caches_dir = self.home / ".t3/caches"
        caches_dir.mkdir(parents=True, exist_ok=True)
        (caches_dir / "antigravity.json").write_text(
            json.dumps({"enabled": True, "installed": True, "status": "ready"}) + "\n",
            encoding="utf-8",
        )
        res_missing_ag = self._run_check(do_fix=False)
        self.assertEqual(res_missing_ag.status, "WARN", f"Expected WARN when enabled provider root missing, got {res_missing_ag}")
        self.assertTrue(any("profile root missing" in d for d in res_missing_ag.details))

        # 5. Missing hook file (~/.claude/settings.json / ~/.codex/hooks.json) MUST NOT downgrade an earlier FAIL to WARN
        (self.home / ".config/opencode/plugins/hermes-self-improvement.js").unlink()
        (self.home / ".claude/settings.json").unlink()
        res_fail_kept = self._run_check(do_fix=False)
        self.assertEqual(res_fail_kept.status, "FAIL", f"Missing hook config must not downgrade FAIL to WARN: {res_fail_kept}")
        self.assertTrue(any("Missing harness plugin" in d for d in res_fail_kept.details))
        self.assertTrue(any("Missing hook config" in d for d in res_fail_kept.details))


class TestCheckIntegrationsDesktopAndLauncherEnv(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.userdata = self.home / ".t3/userdata"
        self.gemini_cfg = self.home / ".gemini/config"
        self.plugin_dir = self.gemini_cfg / "plugins/hermes-self-improvement"
        self.skills_target = self.gemini_cfg / "skills"

        self.skills_target.mkdir(parents=True)
        (self.plugin_dir / "rules").mkdir(parents=True)
        (self.plugin_dir / "rules/AGENTS.md").write_text("# rules\n", encoding="utf-8")
        (self.gemini_cfg / "hooks.json").write_text("{}\n", encoding="utf-8")
        (self.gemini_cfg / "mcp_config.json").write_text("{}\n", encoding="utf-8")

        rules_target = self.plugin_dir / "rules/AGENTS.md"
        for rel in (
            ".claude/CLAUDE.md",
            ".codex/AGENTS.md",
            ".config/opencode/AGENTS.md",
            ".pi/agent/AGENTS.md",
        ):
            p = self.home / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.symlink_to(rules_target)
        for rel in (
            ".config/opencode/plugins/hermes-self-improvement.js",
            ".pi/agent/extensions/hermes-self-improvement.ts",
        ):
            p = self.home / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("// ok\n", encoding="utf-8")
        hook_stub = '{"hooks": ["hook_claude_codex_session_start.py", "hook_claude_codex_stop_review.py"]}\n'
        (self.home / ".claude/settings.json").write_text(hook_stub, encoding="utf-8")
        (self.home / ".codex/hooks.json").write_text(hook_stub, encoding="utf-8")

        self.apps_dir = self.home / ".local/share/applications"
        self.apps_dir.mkdir(parents=True)
        self.env_conf = self.home / ".config/environment.d/50-t3code-probes.conf"
        self.env_conf.parent.mkdir(parents=True)
        self.fish_conf = self.home / ".config/fish/conf.d/t3code-probes.fish"
        self.fish_conf.parent.mkdir(parents=True)

        self.probe_pairs = [(k, "60000") for k in t3v.ALL_PROBE_ENV_KEYS]
        self._write_valid_env_and_fish()

    def _write_valid_env_and_fish(
        self, *, launcher: str = "/usr/bin/t3code-nightly", val: str = "60000"
    ) -> None:
        self.env_conf.write_text(
            "\n".join(f"{k}={val}" for k in t3v.ALL_PROBE_ENV_KEYS)
            + f"\nT3CODE_DESKTOP_LAUNCHER_PATH={launcher}\n",
            encoding="utf-8",
        )
        self.fish_conf.write_text(
            "# comment\n"
            + "\n".join(f"set -gx {k} {val}" for k in t3v.ALL_PROBE_ENV_KEYS)
            + f"\nset -gx T3CODE_DESKTOP_LAUNCHER_PATH {launcher}\n",
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_check(
        self,
        *,
        do_fix: bool = False,
        pkg_name: str = "t3code-nightly-bin",
        systemd_has_probes: bool = True,
        fake_existing_launchers: set[str] | None = None,
    ) -> Any:
        real_is_file = Path.is_file

        def _patched_is_file(path_self: Path) -> bool:
            if fake_existing_launchers is not None and str(path_self) in (
                "/usr/bin/t3code-nightly",
                "/usr/bin/t3code",
            ):
                return str(path_self) in fake_existing_launchers
            return real_is_file(path_self)

        # Parse REAL temp 50-t3code-probes.conf and t3code-probes.fish (no read_probe_env_assignments mock).
        with (
            mock.patch.object(t3v, "HOME", self.home),
            mock.patch.object(t3v, "USERDATA", self.userdata),
            mock.patch.object(t3v, "CACHES", self.home / ".t3/caches"),
            mock.patch.object(t3v, "GEMINI_CONFIG", self.gemini_cfg),
            mock.patch.object(t3v, "PLUGIN_DIR", self.plugin_dir),
            mock.patch.object(t3v, "systemd_user_has_probe_envs", return_value=systemd_has_probes),
            mock.patch.object(Path, "is_file", _patched_is_file),
        ):
            return t3v.check_integrations(do_fix=do_fix, pkg_name=pkg_name)

    def test_systemd_user_has_probe_envs_parsing_and_launcher_requirement(self) -> None:
        pairs = [
            ("T3CODE_A_PROBE_TIMEOUT_MS", "60000"),
            ("T3CODE_DESKTOP_LAUNCHER_PATH", "/usr/bin/t3code-nightly"),
        ]
        self.assertFalse(t3v.systemd_user_has_probe_envs([]))
        with mock.patch.object(
            t3v,
            "run_cmd",
            return_value=(
                0,
                "PATH=/usr/bin\nT3CODE_A_PROBE_TIMEOUT_MS=60000\nT3CODE_DESKTOP_LAUNCHER_PATH=/usr/bin/t3code-nightly\n",
                "",
            ),
        ):
            self.assertTrue(t3v.systemd_user_has_probe_envs(pairs))
        # Missing T3CODE_DESKTOP_LAUNCHER_PATH or wrong channel -> False.
        for bad_out in (
            "T3CODE_A_PROBE_TIMEOUT_MS=60000\n",
            "T3CODE_A_PROBE_TIMEOUT_MS=60000\nT3CODE_DESKTOP_LAUNCHER_PATH=/usr/bin/t3code\n",
            "T3CODE_A_PROBE_TIMEOUT_MS=30000\nT3CODE_DESKTOP_LAUNCHER_PATH=/usr/bin/t3code-nightly\n",
        ):
            with mock.patch.object(t3v, "run_cmd", return_value=(0, bad_out, "")):
                self.assertFalse(t3v.systemd_user_has_probe_envs(pairs))
        with mock.patch.object(t3v, "run_cmd", return_value=(1, "", "no dbus")):
            self.assertFalse(t3v.systemd_user_has_probe_envs(pairs))

        # Verify check_integrations ALWAYS passes ALL 7 timeouts AND exact T3CODE_DESKTOP_LAUNCHER_PATH
        # to systemd_user_has_probe_envs — even when 50-t3code-probes.conf is missing or has 1 of 7 keys!
        url_desktop = self.apps_dir / "com.t3tools.T3Code.desktop"
        url_desktop.write_text("[Desktop Entry]\nExec=/usr/bin/t3code-nightly %U\n", encoding="utf-8")
        for conf_state in ("valid", "missing", "one-of-seven"):
            if conf_state == "valid":
                self._write_valid_env_and_fish()
            elif conf_state == "missing":
                self.env_conf.unlink(missing_ok=True)
            else:
                self.env_conf.write_text(
                    "T3CODE_CLAUDE_PROBE_TIMEOUT_MS=60000\nT3CODE_DESKTOP_LAUNCHER_PATH=/usr/bin/t3code-nightly\n",
                    encoding="utf-8",
                )
            captured: list[list[tuple[str, str]]] = []

            def _spy_sd(expected: list[tuple[str, str]], cap: list[list[tuple[str, str]]] = captured) -> bool:
                cap.append(list(expected))
                return True

            with (
                mock.patch.object(t3v, "HOME", self.home),
                mock.patch.object(t3v, "USERDATA", self.userdata),
                mock.patch.object(t3v, "CACHES", self.home / ".t3/caches"),
                mock.patch.object(t3v, "GEMINI_CONFIG", self.gemini_cfg),
                mock.patch.object(t3v, "PLUGIN_DIR", self.plugin_dir),
                mock.patch.object(t3v, "systemd_user_has_probe_envs", side_effect=_spy_sd),
            ):
                res = t3v.check_integrations(do_fix=False, pkg_name="t3code-nightly-bin")
            self.assertEqual(
                captured,
                [[*self.probe_pairs, ("T3CODE_DESKTOP_LAUNCHER_PATH", "/usr/bin/t3code-nightly")]],
                f"systemd check must always require all 7 keys + launcher (state={conf_state})",
            )
            if conf_state == "valid":
                self.assertEqual(res.status, "PASS")
            else:
                self.assertEqual(res.status, "WARN", f"state={conf_state} must WARN, got {res}")

    def test_env_conf_and_fish_conf_all_7_keys_low_values_missing_and_long_fish_opts(self) -> None:
        launchers = {"/usr/bin/t3code-nightly", "/usr/bin/t3code"}

        # 1. Missing 50-t3code-probes.conf and missing t3code-probes.fish -> WARN without --fix; created by --fix!
        self.env_conf.unlink()
        self.fish_conf.unlink()
        res_missing = self._run_check(do_fix=False, fake_existing_launchers=launchers)
        self.assertEqual(res_missing.status, "WARN")
        self.assertTrue(any("Missing" in d and "50-t3code-probes.conf" in d for d in res_missing.details))
        self.assertTrue(any("Missing" in d and "t3code-probes.fish" in d for d in res_missing.details))

        res_created = self._run_check(do_fix=True, fake_existing_launchers=launchers)
        self.assertEqual(res_created.status, "PASS", f"Expected PASS after creation, got {res_created}")
        self.assertTrue(self.env_conf.is_file() and self.fish_conf.is_file())
        self.assertTrue(
            any("systemctl --user set-environment T3CODE_DESKTOP_LAUNCHER_PATH=/usr/bin/t3code-nightly" in f for f in res_created.fixed),
            f"Expected live-session hint in fixed: {res_created.fixed}",
        )
        self.assertEqual(self._run_check(do_fix=False, fake_existing_launchers=launchers).status, "PASS")

        # 2. 1-of-7 keys in 50-t3code-probes.conf AND 1-of-7 in t3code.desktop MUST NOT silently pass!
        self.env_conf.write_text(
            "T3CODE_CLAUDE_PROBE_TIMEOUT_MS=60000\nT3CODE_DESKTOP_LAUNCHER_PATH=/usr/bin/t3code-nightly\n",
            encoding="utf-8",
        )
        main_desktop = self.apps_dir / "t3code.desktop"
        main_desktop.write_text(
            "[Desktop Entry]\nExec=env T3CODE_CLAUDE_PROBE_TIMEOUT_MS=60000 T3CODE_DESKTOP_LAUNCHER_PATH=/usr/bin/t3code-nightly t3code-nightly %U\n",
            encoding="utf-8",
        )
        res_one = self._run_check(do_fix=False, fake_existing_launchers=launchers)
        self.assertEqual(res_one.status, "WARN")
        self.assertTrue(any("missing 6/7 probe key(s)" in d for d in res_one.details), f"Got {res_one.details}")
        self.assertTrue(any("t3code.desktop" in d for d in res_one.details), f"t3code.desktop must also fail on 1/7 keys: {res_one.details}")

        res_one_fix = self._run_check(do_fix=True, fake_existing_launchers=launchers)
        self.assertEqual(res_one_fix.status, "PASS", f"Expected PASS after fix, got {res_one_fix}")
        env_lines = self.env_conf.read_text(encoding="utf-8").splitlines()
        for k in t3v.ALL_PROBE_ENV_KEYS:
            self.assertIn(f"{k}=60000", env_lines)
        self.assertIn("TryExec=t3code-nightly", main_desktop.read_text(encoding="utf-8").splitlines())
        main_desktop.unlink()

        # 3. Low / invalid timeout values (5, 30000, 2147483648) -> WARN without --fix, restored to 60000 by --fix.
        for bad_val in ("5", "30000", "2147483648", "notanumber"):
            self.env_conf.write_text(
                "\n".join(
                    f"{k}={bad_val if k == 'T3CODE_CLAUDE_PROBE_TIMEOUT_MS' else '60000'}"
                    for k in t3v.ALL_PROBE_ENV_KEYS
                )
                + "\nT3CODE_DESKTOP_LAUNCHER_PATH=/usr/bin/t3code-nightly\n",
                encoding="utf-8",
            )
            res_low = self._run_check(do_fix=False, fake_existing_launchers=launchers)
            self.assertEqual(res_low.status, "WARN", f"Low/bad value {bad_val!r} must WARN, got {res_low}")
            self.assertTrue(any(f"T3CODE_CLAUDE_PROBE_TIMEOUT_MS={bad_val}" in d for d in res_low.details))
            res_low_fix = self._run_check(do_fix=True, fake_existing_launchers=launchers)
            self.assertEqual(res_low_fix.status, "PASS", f"Expected PASS after fix for {bad_val!r}, got {res_low_fix}")
            self.assertIn("T3CODE_CLAUDE_PROBE_TIMEOUT_MS=60000", self.env_conf.read_text(encoding="utf-8").splitlines())

        # 3b. Strict canonical 50-t3code-probes.conf: reject backslash line continuations (both assignment and
        #     comment lines), unbalanced/mixed quotes, and arbitrary extra lines; regenerate cleanly under --fix.
        env_valid_body = (
            "# Header comment\n"
            + "\n".join(f"{k}=60000" for k in t3v.ALL_PROBE_ENV_KEYS)
            + "\nT3CODE_DESKTOP_LAUNCHER_PATH=/usr/bin/t3code-nightly\n"
        )
        bad_env_contents = (
            env_valid_body.replace(
                "T3CODE_CLAUDE_PROBE_TIMEOUT_MS=60000",
                "T3CODE_CLAUDE_PROBE_TIMEOUT_MS=60000 \\",
            ),
            "# broken header \\\n" + env_valid_body,
            env_valid_body.replace(
                "T3CODE_CLAUDE_PROBE_TIMEOUT_MS=60000",
                "T3CODE_CLAUDE_PROBE_TIMEOUT_MS='60000",
            ),
            env_valid_body.replace(
                "T3CODE_CLAUDE_PROBE_TIMEOUT_MS=60000",
                "T3CODE_CLAUDE_PROBE_TIMEOUT_MS='60000\"",
            ),
            env_valid_body + "FOO=bar\n",
        )
        for bad_env_txt in bad_env_contents:
            self.env_conf.write_text(bad_env_txt, encoding="utf-8")
            res_be = self._run_check(do_fix=False, fake_existing_launchers=launchers)
            self.assertEqual(res_be.status, "WARN", f"Malformed env.conf must WARN ({bad_env_txt!r}), got {res_be}")
            self.assertTrue(any("non-canonical/unexpected" in d for d in res_be.details), f"Got {res_be.details}")
            res_be_fix = self._run_check(do_fix=True, fake_existing_launchers=launchers)
            self.assertEqual(res_be_fix.status, "PASS", f"Expected PASS after env.conf fix, got {res_be_fix}")
            self.assertEqual(
                self.env_conf.read_text(encoding="utf-8").splitlines(),
                env_valid_body.splitlines(),
            )

        # 4. Fish long options / conflicting / erase / universal / chained / fragmented var name /
        #    backslash continuation / if...end blocks MUST be caught & cleanly regenerated with zero orphans!
        fish_valid_body = (
            "# comment\n"
            + "\n".join(f"set -gx {k} 60000" for k in t3v.ALL_PROBE_ENV_KEYS)
            + "\nset -gx T3CODE_DESKTOP_LAUNCHER_PATH /usr/bin/t3code-nightly\n"
        )
        for bad_fish_extra in (
            "set --global --export T3CODE_DESKTOP_LAUNCHER_PATH /usr/bin/t3code\n",
            "set --global --export T3CODE_DESKTOP_LAUNCHER_PATH /usr/bin/t3code-nightly\n",
            "set --erase T3CODE_DESKTOP_LAUNCHER_PATH\n",
            "set --universal T3CODE_DESKTOP_LAUNCHER_PATH /usr/bin/t3code-nightly\n",
            "set -U T3CODE_CLAUDE_PROBE_TIMEOUT_MS 5\n",
            "set -gx FOO 1; set -gx T3CODE_DESKTOP_LAUNCHER_PATH /bad\n",
            "set T3CODE_DESKTOP_LAUNCHER_PATH /usr/bin/t3code-nightly\n",
            'set -gx T3CODE_DESKTOP_LAUNCHER_"PATH" /bad\n',
            "set -gx T3CODE_CLAUDE_PROBE_TIMEOUT_MS 60000 \\\n",
            "if status is-interactive\n    set -gx T3CODE_CLAUDE_PROBE_TIMEOUT_MS 5000\nend\n",
        ):
            self.fish_conf.write_text(fish_valid_body + bad_fish_extra, encoding="utf-8")
            res_bf = self._run_check(do_fix=False, fake_existing_launchers=launchers)
            self.assertEqual(res_bf.status, "WARN", f"Fish override {bad_fish_extra!r} must WARN, got {res_bf}")
            self.assertTrue(any("non-canonical/conflicting" in d for d in res_bf.details), f"Got {res_bf.details}")
            res_bf_fix = self._run_check(do_fix=True, fake_existing_launchers=launchers)
            self.assertEqual(res_bf_fix.status, "PASS", f"Expected PASS after fish fix, got {res_bf_fix}")
            self.assertEqual(
                self.fish_conf.read_text(encoding="utf-8").splitlines(),
                fish_valid_body.splitlines(),
            )
        fish_bin = shutil.which("fish")
        if fish_bin:
            fish_env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": str(self.home),
                "XDG_CONFIG_HOME": str(self.home / ".config"),
                "XDG_DATA_HOME": str(self.home / ".local/share"),
                "XDG_CACHE_HOME": str(self.home / ".cache"),
            }
            chk = subprocess.run(
                [fish_bin, "--no-execute", str(self.fish_conf)],
                capture_output=True,
                text=True,
                env=fish_env,
                timeout=10,
            )
            self.assertEqual(chk.returncode, 0, f"fish --no-execute failed: {chk.stderr}")

        # 5. Channel switch to stable (t3code-bin) updates both conf and fish cleanly.
        res_stable_warn = self._run_check(do_fix=False, pkg_name="t3code-bin", fake_existing_launchers=launchers)
        self.assertEqual(res_stable_warn.status, "WARN")
        res_stable_fix = self._run_check(do_fix=True, pkg_name="t3code-bin", fake_existing_launchers=launchers)
        self.assertEqual(res_stable_fix.status, "PASS", f"Expected PASS, got {res_stable_fix}")
        self.assertIn("T3CODE_DESKTOP_LAUNCHER_PATH=/usr/bin/t3code", self.env_conf.read_text(encoding="utf-8").splitlines())
        self.assertNotIn("T3CODE_DESKTOP_LAUNCHER_PATH=/usr/bin/t3code-nightly", self.env_conf.read_text(encoding="utf-8").splitlines())
        self.assertIn("set -gx T3CODE_DESKTOP_LAUNCHER_PATH /usr/bin/t3code", self.fish_conf.read_text(encoding="utf-8").splitlines())

    def test_url_desktop_and_main_desktop_strict_exec_grammar_ini_tryexec_and_values(self) -> None:
        launchers = {"/usr/bin/t3code-nightly", "/usr/bin/t3code"}
        url_desktop = self.apps_dir / "com.t3tools.T3Code.desktop"
        main_desktop = self.apps_dir / "t3code.desktop"
        probe_env_str = " ".join(f"{k}={v}" for k, v in self.probe_pairs)
        full_env_str = f"{probe_env_str} T3CODE_DESKTOP_LAUNCHER_PATH=/usr/bin/t3code-nightly"

        # 1. com.t3tools.T3Code.desktop without env wrapper PASSES when systemd exports all 7 timeouts + launcher,
        #    and WARNs when systemd lacks them (fixing with ALL 7 timeouts + T3CODE_DESKTOP_LAUNCHER_PATH).
        url_desktop.write_text("[Desktop Entry]\nExec=/usr/bin/t3code-nightly %U\n", encoding="utf-8")
        res_sd_ok = self._run_check(do_fix=False, systemd_has_probes=True, fake_existing_launchers=launchers)
        self.assertEqual(res_sd_ok.status, "PASS", f"Expected PASS when systemd has all envs, got {res_sd_ok}")

        # FreeDesktop optional spaces around '=' with valid value -> PASS.
        url_desktop.write_text("[Desktop Entry]\nExec = /usr/bin/t3code-nightly %U\n", encoding="utf-8")
        self.assertEqual(
            self._run_check(do_fix=False, systemd_has_probes=True, fake_existing_launchers=launchers).status,
            "PASS",
        )
        url_desktop.write_text("[Desktop Entry]\nExec=/usr/bin/t3code-nightly %U\n", encoding="utf-8")

        res_nosd_warn = self._run_check(do_fix=False, systemd_has_probes=False, fake_existing_launchers=launchers)
        self.assertEqual(res_nosd_warn.status, "WARN", f"Expected WARN without systemd envs, got {res_nosd_warn}")
        self.assertTrue(
            any("systemctl --user set-environment T3CODE_DESKTOP_LAUNCHER_PATH=/usr/bin/t3code-nightly" in d for d in res_nosd_warn.details),
            f"Expected live-session export hint, got {res_nosd_warn.details}",
        )
        res_nosd_fix = self._run_check(do_fix=True, systemd_has_probes=False, fake_existing_launchers=launchers)
        self.assertEqual(res_nosd_fix.status, "PASS")
        self.assertEqual(
            url_desktop.read_text(encoding="utf-8"),
            f"[Desktop Entry]\nExec=env {full_env_str} /usr/bin/t3code-nightly %U\n",
        )

        # Existing valid env-wrapped com.t3tools.T3Code.desktop (including /usr/bin/env and double-quoted args)
        # PASSES without churn when systemd has required envs.
        res_wrapped_ok = self._run_check(do_fix=True, systemd_has_probes=True, fake_existing_launchers=launchers)
        self.assertEqual(res_wrapped_ok.status, "PASS")
        self.assertEqual(res_wrapped_ok.fixed, [])

        url_desktop.write_text(
            '[Desktop Entry]\nExec=/usr/bin/env "T3CODE_CLAUDE_PROBE_TIMEOUT_MS=60000" "/usr/bin/t3code-nightly" %U\n',
            encoding="utf-8",
        )
        self.assertEqual(
            self._run_check(do_fix=False, systemd_has_probes=True, fake_existing_launchers=launchers).status,
            "PASS",
        )

        # 2. Strict grammar, token order, exact values, exact ['%U'] trailing args, stale vars, /opt bypass,
        #    and spaced bad overrides ALL fail closed EVEN when systemd_has_probes=True!
        bad_url_execs = (
            "Exec=/opt/t3code-nightly/t3code %U",
            "Exec = /opt/t3code-nightly/t3code %U",
            "Exec=/usr/bin/t3code-nightly",
            "Exec=/usr/bin/t3code-nightly %F",
            "Exec=/usr/bin/t3code-nightly --foo %U",
            "Exec=/usr/bin/t3code-nightly %U %U",
            "Exec=/usr/bin/t3code-nightly %Z; rm x",
            'Exec=/usr/bin/t3code-nightly "%Z; rm x"',
            'Exec=/usr/bin/t3code-nightly "%U"',
            "Exec=env PATH=/evil /usr/bin/t3code-nightly %U",
            "Exec=env LD_PRELOAD=/evil.so /usr/bin/t3code-nightly %U",
            "Exec=env FOO=bar /usr/bin/t3code-nightly %U",
            "Exec=env T3CODE_LEGACY_TIMEOUT_MS=5000 /usr/bin/t3code-nightly %U",
            "Exec=env T3CODE_CLAUDE_PROBE_TIMEOUT_MS=5000 /usr/bin/t3code-nightly %U",
            "Exec=env T3CODE_DESKTOP_LAUNCHER_PATH=/opt/t3code-nightly/t3code /usr/bin/t3code-nightly %U",
            "Exec=env T3CODE_DESKTOP_LAUNCHER_PATH=/usr/bin/t3code /usr/bin/t3code-nightly %U",
            "Exec=env /usr/bin/t3code-nightly T3CODE_DESKTOP_LAUNCHER_PATH=/usr/bin/t3code-nightly %U",
            "Exec=T3CODE_CLAUDE_PROBE_TIMEOUT_MS=60000 /usr/bin/t3code-nightly %U",
            "Exec=env T3CODE_CLAUDE_PROBE_TIMEOUT_MS='60000' /usr/bin/t3code-nightly %U",
            'Exec=env "T3CODE_CLAUDE_PROBE_TIMEOUT_MS=60000 /usr/bin/t3code-nightly %U',
            'Exec=env T3CODE_CLAUDE_PROBE_TIMEOUT_MS="60000" /usr/bin/t3code-nightly %U',
            'Exec=env "T3CODE_CLAUDE_PROBE_TIMEOUT_MS=60000\\x" /usr/bin/t3code-nightly %U',
            "Exec=env -u T3CODE_CLAUDE_PROBE_TIMEOUT_MS /usr/bin/t3code-nightly %U",
            "Exec=env /usr/bin/t3code-nightly %U",
            "Exec=env T3CODE_CLAUDE_PROBE_TIMEOUT_MS=60000 T3CODE_CLAUDE_PROBE_TIMEOUT_MS=60000 /usr/bin/t3code-nightly %U",
        )
        for bad_exec in bad_url_execs:
            url_desktop.write_text(f"[Desktop Entry]\n{bad_exec}\n", encoding="utf-8")
            res_bad = self._run_check(do_fix=False, systemd_has_probes=True, fake_existing_launchers=launchers)
            self.assertEqual(res_bad.status, "WARN", f"Expected WARN for {bad_exec!r}, got {res_bad}")
            res_fixed = self._run_check(do_fix=True, systemd_has_probes=True, fake_existing_launchers=launchers)
            self.assertEqual(res_fixed.status, "PASS", f"Expected PASS after fix for {bad_exec!r}, got {res_fixed}")
            self.assertEqual(
                url_desktop.read_text(encoding="utf-8"),
                "[Desktop Entry]\nExec=/usr/bin/t3code-nightly %U\n",
            )

        # 2b. INI section scoping: missing Exec=, duplicate Exec=/TryExec=, and untouched [Desktop Action].
        action_block = "[Desktop Action new-window]\nName=New Window\nExec=/usr/bin/t3code-nightly --new-window\n"
        # Missing Exec= inside [Desktop Entry] (even though [Desktop Action] has Exec=!) -> WARN, inserted under [Desktop Entry].
        url_desktop.write_text(f"[Desktop Entry]\nName=T3 Code\n{action_block}", encoding="utf-8")
        res_no_exec = self._run_check(do_fix=False, systemd_has_probes=True, fake_existing_launchers=launchers)
        self.assertEqual(res_no_exec.status, "WARN")
        self.assertTrue(any("missing Exec= in [Desktop Entry]" in d for d in res_no_exec.details))
        res_ins = self._run_check(do_fix=True, systemd_has_probes=True, fake_existing_launchers=launchers)
        self.assertEqual(res_ins.status, "PASS", f"Expected PASS after insert, got {res_ins}")
        self.assertEqual(
            url_desktop.read_text(encoding="utf-8"),
            f"[Desktop Entry]\nExec=/usr/bin/t3code-nightly %U\nName=T3 Code\n{action_block}",
        )

        # Duplicate Exec= (spaced second override) + duplicate TryExec= -> WARN, deduplicated under --fix while keeping [Desktop Action].
        url_desktop.write_text(
            f"[Desktop Entry]\nExec=/usr/bin/t3code-nightly %U\nExec = /opt/evil %U\nTryExec=/usr/bin/t3code-nightly\nTryExec = /opt/evil\n{action_block}",
            encoding="utf-8",
        )
        res_dup = self._run_check(do_fix=False, systemd_has_probes=True, fake_existing_launchers=launchers)
        self.assertEqual(res_dup.status, "WARN")
        self.assertTrue(any("duplicate Exec= entries" in d for d in res_dup.details))
        self.assertTrue(any("duplicate TryExec= entries" in d for d in res_dup.details))
        res_dedup = self._run_check(do_fix=True, systemd_has_probes=True, fake_existing_launchers=launchers)
        self.assertEqual(res_dedup.status, "PASS", f"Expected PASS after dedup, got {res_dedup}")
        self.assertEqual(
            url_desktop.read_text(encoding="utf-8"),
            f"[Desktop Entry]\nExec=/usr/bin/t3code-nightly %U\nTryExec=/usr/bin/t3code-nightly\n{action_block}",
        )

        # Missing [Desktop Entry] section or duplicate [Desktop Entry] section -> WARN fail closed even under --fix.
        for bad_ini in (
            "Name=NoSection\nExec=/usr/bin/t3code-nightly %U\n",
            "[Desktop Entry]\nExec=/usr/bin/t3code-nightly %U\n[Desktop Entry]\nExec=/opt/evil %U\n",
        ):
            url_desktop.write_text(bad_ini, encoding="utf-8")
            self.assertEqual(
                self._run_check(do_fix=True, systemd_has_probes=True, fake_existing_launchers=launchers).status,
                "WARN",
            )

        # 3. Channel switch to stable (t3code-bin): /usr/bin/t3code-nightly MUST NOT substring-match /usr/bin/t3code!
        self._write_valid_env_and_fish(launcher="/usr/bin/t3code")
        url_desktop.write_text("[Desktop Entry]\nExec=/usr/bin/t3code-nightly %U\n", encoding="utf-8")
        res_sw_warn = self._run_check(
            do_fix=False, pkg_name="t3code-bin", systemd_has_probes=True, fake_existing_launchers=launchers
        )
        self.assertEqual(res_sw_warn.status, "WARN", f"Nightly launcher must WARN on t3code-bin: {res_sw_warn}")
        res_sw_fix = self._run_check(
            do_fix=True, pkg_name="t3code-bin", systemd_has_probes=True, fake_existing_launchers=launchers
        )
        self.assertEqual(res_sw_fix.status, "PASS")
        self.assertEqual(
            url_desktop.read_text(encoding="utf-8"),
            "[Desktop Entry]\nExec=/usr/bin/t3code %U\n",
        )
        url_desktop.unlink()

        # 4. t3code.desktop enforces strict grammar, exact values, exact ['%U'], AND TryExec= channel sync.
        self._write_valid_env_and_fish(launcher="/usr/bin/t3code-nightly")
        expected_main_exec = f"Exec=env {full_env_str} t3code-nightly %U"
        bad_main_execs = (
            f"Exec=env {probe_env_str} t3code-nightly %U",
            "Exec=t3code-nightly %U",
            f"Exec=env {full_env_str} t3code-nightly",
            f"Exec=env {full_env_str} t3code-nightly %F",
            f'Exec=env {full_env_str} t3code-nightly "%U"',
            f"Exec=env PATH=/evil {full_env_str} t3code-nightly %U",
            f"Exec=env LD_PRELOAD=/evil.so {full_env_str} t3code-nightly %U",
            f"Exec=env {probe_env_str} T3CODE_DESKTOP_LAUNCHER_PATH=/usr/bin/t3code t3code-nightly %U",
            f"Exec=env {probe_env_str.replace('T3CODE_CLAUDE_PROBE_TIMEOUT_MS=60000', 'T3CODE_CLAUDE_PROBE_TIMEOUT_MS=5000')} T3CODE_DESKTOP_LAUNCHER_PATH=/usr/bin/t3code-nightly t3code-nightly %U",
            f"Exec=env t3code-nightly {full_env_str} %U",
            f"Exec={full_env_str} t3code-nightly %U",
            f"Exec=env {full_env_str.replace('60000', chr(39) + '60000' + chr(39), 1)} t3code-nightly %U",
            f'Exec=env "{full_env_str} t3code-nightly %U',
        )
        for bad_exec in bad_main_execs:
            main_desktop.write_text(
                f"[Desktop Entry]\n{bad_exec}\nTryExec=t3code-nightly\n",
                encoding="utf-8",
            )
            res_mw = self._run_check(do_fix=False, systemd_has_probes=True, fake_existing_launchers=launchers)
            self.assertEqual(res_mw.status, "WARN", f"Expected WARN on t3code.desktop for {bad_exec!r}, got {res_mw}")
            res_mf = self._run_check(do_fix=True, systemd_has_probes=True, fake_existing_launchers=launchers)
            self.assertEqual(res_mf.status, "PASS", f"Expected PASS after fix for {bad_exec!r}, got {res_mf}")
            self.assertEqual(
                main_desktop.read_text(encoding="utf-8"),
                f"[Desktop Entry]\n{expected_main_exec}\nTryExec=t3code-nightly\n",
            )

        # Missing TryExec= on t3code.desktop MUST WARN and be inserted under [Desktop Entry] by --fix.
        main_desktop.write_text(f"[Desktop Entry]\n{expected_main_exec}\nName=T3 Code\n", encoding="utf-8")
        res_missing_try = self._run_check(do_fix=False, systemd_has_probes=True, fake_existing_launchers=launchers)
        self.assertEqual(res_missing_try.status, "WARN", f"Missing TryExec= on t3code.desktop must WARN, got {res_missing_try}")
        self.assertTrue(any("missing TryExec=t3code-nightly in [Desktop Entry]" in d for d in res_missing_try.details))
        res_missing_try_fix = self._run_check(do_fix=True, systemd_has_probes=True, fake_existing_launchers=launchers)
        self.assertEqual(res_missing_try_fix.status, "PASS", f"Expected PASS after TryExec insert, got {res_missing_try_fix}")
        self.assertEqual(
            main_desktop.read_text(encoding="utf-8"),
            f"[Desktop Entry]\nTryExec=t3code-nightly\n{expected_main_exec}\nName=T3 Code\n",
        )

        # TryExec= channel switch drift on t3code.desktop (nightly -> stable) is detected & fixed alongside Exec=.
        self._write_valid_env_and_fish(launcher="/usr/bin/t3code")
        res_try_warn = self._run_check(
            do_fix=False, pkg_name="t3code-bin", systemd_has_probes=True, fake_existing_launchers=launchers
        )
        self.assertEqual(res_try_warn.status, "WARN")
        self.assertTrue(any("TryExec=t3code-nightly" in d for d in res_try_warn.details))
        res_try_fix = self._run_check(
            do_fix=True, pkg_name="t3code-bin", systemd_has_probes=True, fake_existing_launchers=launchers
        )
        self.assertEqual(res_try_fix.status, "PASS", f"Expected PASS, got {res_try_fix}")
        expected_stable_exec = (
            f"Exec=env {probe_env_str} T3CODE_DESKTOP_LAUNCHER_PATH=/usr/bin/t3code t3code %U"
        )
        self.assertEqual(
            main_desktop.read_text(encoding="utf-8"),
            f"[Desktop Entry]\nTryExec=t3code\n{expected_stable_exec}\nName=T3 Code\n",
        )

    def test_symlink_safety_refuses_overwrite_under_fix_and_atomic_write(self) -> None:
        launchers = {"/usr/bin/t3code-nightly", "/usr/bin/t3code"}
        ext_dir = self.home / "dotfiles"
        ext_dir.mkdir()

        # Direct _write_text_atomic(refuse_symlink=True) raises ELOOP on symlinked file AND symlinked parent dir.
        real_target = ext_dir / "target.conf"
        real_target.write_text("original\n", encoding="utf-8")
        sym_path = self.home / "sym.conf"
        sym_path.symlink_to(real_target)
        with self.assertRaises(OSError) as cm:
            t3v._write_text_atomic(sym_path, "overwritten\n", refuse_symlink=True)
        self.assertEqual(cm.exception.errno, errno.ELOOP)
        self.assertTrue(sym_path.is_symlink())
        self.assertEqual(real_target.read_text(encoding="utf-8"), "original\n")

        sym_parent = self.home / "sym-parent"
        sym_parent.symlink_to(ext_dir)
        with self.assertRaises(OSError) as cm_parent:
            t3v._write_text_atomic(sym_parent / "new.conf", "via-symlink-dir\n", refuse_symlink=True)
        self.assertEqual(cm_parent.errno if hasattr(cm_parent, "errno") else cm_parent.exception.errno, errno.ELOOP)
        self.assertFalse((ext_dir / "new.conf").exists())

        # Dir-fd pinned _write_text_atomic(refuse_symlink=True): keeps validated parent dir_fd pinned
        # across temp creation, lstat, os.replace(src_dir_fd=dir_fd, dst_dir_fd=dir_fd), and fsync(dir_fd).
        # Even if path.parent is swapped for a symlink mid-write, the write lands ONLY in the original dir inode!
        pinned_dir = self.home / "pinned-dir"
        pinned_dir.mkdir()
        pinned_target = pinned_dir / "safe.conf"
        pinned_target.write_text("before\n", encoding="utf-8")
        os.chmod(pinned_target, 0o600)
        moved_dir = self.home / "pinned-dir-moved"
        decoy_dir = self.home / "decoy-dir"
        decoy_dir.mkdir()
        seen_dir_fds: list[tuple[int | None, int | None]] = []
        real_replace = os.replace

        def _racy_replace(src: Any, dst: Any, *, src_dir_fd: int | None = None, dst_dir_fd: int | None = None) -> None:
            seen_dir_fds.append((src_dir_fd, dst_dir_fd))
            # Simulate attacker swapping path.parent -> symlink to decoy_dir right before os.replace!
            if pinned_dir.exists() and not pinned_dir.is_symlink():
                pinned_dir.rename(moved_dir)
                pinned_dir.symlink_to(decoy_dir)
            real_replace(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

        with mock.patch("os.replace", side_effect=_racy_replace):
            t3v._write_text_atomic(pinned_target, "after-pinned\n", refuse_symlink=True)
        self.assertEqual(len(seen_dir_fds), 1)
        self.assertIsInstance(seen_dir_fds[0][0], int)
        self.assertEqual(seen_dir_fds[0][0], seen_dir_fds[0][1])
        self.assertEqual((moved_dir / "safe.conf").read_text(encoding="utf-8"), "after-pinned\n")
        self.assertEqual(stat.S_IMODE(os.stat(moved_dir / "safe.conf").st_mode), 0o600)
        self.assertFalse((decoy_dir / "safe.conf").exists())

        # Symlinked drifted env_conf, fish_conf, url_desktop, and main_desktop MUST NOT be overwritten under --fix!
        self.env_conf.unlink()
        self.fish_conf.unlink()
        ext_env = ext_dir / "50-t3code-probes.conf"
        ext_env.write_text("T3CODE_CLAUDE_PROBE_TIMEOUT_MS=60000\n", encoding="utf-8")
        self.env_conf.symlink_to(ext_env)

        ext_fish = ext_dir / "t3code-probes.fish"
        ext_fish.write_text("set -gx T3CODE_CLAUDE_PROBE_TIMEOUT_MS 60000\n", encoding="utf-8")
        self.fish_conf.symlink_to(ext_fish)

        ext_url = ext_dir / "com.t3tools.T3Code.desktop"
        ext_url.write_text("[Desktop Entry]\nExec=/opt/t3code-nightly/t3code %U\n", encoding="utf-8")
        url_desktop = self.apps_dir / "com.t3tools.T3Code.desktop"
        url_desktop.symlink_to(ext_url)

        ext_main = ext_dir / "t3code.desktop"
        ext_main.write_text("[Desktop Entry]\nExec=t3code-nightly %U\nTryExec=t3code\n", encoding="utf-8")
        main_desktop = self.apps_dir / "t3code.desktop"
        main_desktop.symlink_to(ext_main)

        res_sym = self._run_check(do_fix=True, systemd_has_probes=True, fake_existing_launchers=launchers)
        self.assertEqual(res_sym.status, "WARN", f"Symlinked configs must WARN under --fix, got {res_sym}")
        self.assertEqual(res_sym.fixed, [], f"Symlinked configs must NEVER be written: {res_sym.fixed}")
        for sym, target, orig in (
            (self.env_conf, ext_env, "T3CODE_CLAUDE_PROBE_TIMEOUT_MS=60000\n"),
            (self.fish_conf, ext_fish, "set -gx T3CODE_CLAUDE_PROBE_TIMEOUT_MS 60000\n"),
            (url_desktop, ext_url, "[Desktop Entry]\nExec=/opt/t3code-nightly/t3code %U\n"),
            (main_desktop, ext_main, "[Desktop Entry]\nExec=t3code-nightly %U\nTryExec=t3code\n"),
        ):
            self.assertTrue(sym.is_symlink(), f"{sym} must remain a symlink")
            self.assertEqual(target.read_text(encoding="utf-8"), orig)
            self.assertTrue(
                any(f"Refusing to overwrite symlinked {sym}" in d for d in res_sym.details),
                f"Expected refusal detail for {sym}, got {res_sym.details}",
            )

        # Dangling symlink -> WARN (not silently ignored or replaced).
        ext_env.unlink()
        ext_fish.unlink()
        ext_url.unlink()
        ext_main.unlink()
        res_dang = self._run_check(do_fix=True, systemd_has_probes=True, fake_existing_launchers=launchers)
        self.assertEqual(res_dang.status, "WARN")
        self.assertTrue(any("Dangling symlink:" in d for d in res_dang.details))

        # Non-regular paths (real directory, symlink-to-directory, AND FIFO) at all 4 config/desktop paths
        # MUST fail closed with WARN and NEVER be skipped, hung on, or overwritten under --fix!
        for p in (self.env_conf, self.fish_conf, url_desktop, main_desktop):
            p.unlink(missing_ok=True)
        for kind in ("real-dir", "symlink-to-dir", "fifo"):
            for idx, p in enumerate((self.env_conf, self.fish_conf, url_desktop, main_desktop)):
                if kind == "real-dir":
                    p.mkdir()
                elif kind == "symlink-to-dir":
                    target_dir = ext_dir / f"dir-target-{idx}"
                    target_dir.mkdir(exist_ok=True)
                    p.symlink_to(target_dir)
                else:
                    os.mkfifo(p)
            res_nonreg = self._run_check(do_fix=True, systemd_has_probes=True, fake_existing_launchers=launchers)
            self.assertEqual(res_nonreg.status, "WARN", f"{kind} must WARN, got {res_nonreg}")
            self.assertEqual(res_nonreg.fixed, [], f"{kind} must NEVER be overwritten: {res_nonreg.fixed}")
            for p in (self.env_conf, self.fish_conf, url_desktop, main_desktop):
                self.assertTrue(
                    any(f"Non-regular path (expected regular file): {p}" in d for d in res_nonreg.details),
                    f"Missing Non-regular WARN for {p} ({kind}): {res_nonreg.details}",
                )
                if kind == "real-dir":
                    self.assertTrue(p.is_dir() and not p.is_symlink())
                    p.rmdir()
                elif kind == "symlink-to-dir":
                    self.assertTrue(p.is_symlink())
                    p.unlink()
                else:
                    self.assertTrue(stat.S_ISFIFO(os.lstat(p).st_mode))
                    p.unlink()


class TestMainPostStartupPatchesRefresh(unittest.TestCase):
    def _run_main(
        self,
        argv: list[str],
        *,
        server_running: bool | list[bool] = True,
        predating: bool | list[bool] = False,
        packages_seq: list[dict[str, str]] | None = None,
        runtime_initial: dict[str, Any] | None = None,
        runtime_after_wait: dict[str, Any] | None = None,
        last_checked: dict[str, Any] | None = None,
        check_package_ver_override: str | None = "__DEFAULT__",
    ) -> tuple[int, dict[str, Any]]:
        post_wait_payload = {
            "package": "0.1.18_nightly.20261222.6600-1",
            "upstream_version": "0.1.18-nightly.20261222.6600",
            "active_sync": None,
            "patches": [{"id": "pr-50251", "enabled": True, "applied": True}],
        }
        rt_init = runtime_initial if runtime_initial is not None else {
            "pid": 4082,
            "startedAt": "2026-12-22T01:46:27.206Z",
            "serverVersion": "0.1.18-nightly.20261222.6600",
        }
        rt_post = runtime_after_wait if runtime_after_wait is not None else rt_init
        pkgs_iter = iter(
            packages_seq
            if packages_seq is not None
            else [{"t3code-nightly-bin": "0.1.18_nightly.20261222.6600-1"}] * 4
        )
        running_iter = iter(server_running) if isinstance(server_running, list) else None
        predating_iter = iter(predating) if isinstance(predating, list) else None
        seen: dict[str, Any] = {"events": []}

        def _fake_pkgs() -> dict[str, str]:
            try:
                val = next(pkgs_iter)
            except StopIteration:
                val = (packages_seq or [{"t3code-nightly-bin": "0.1.18_nightly.20261222.6600-1"}])[-1]
            seen["last_pkgs"] = val
            return val

        def _fake_running(_rt: Any) -> bool:
            if running_iter is None:
                return bool(server_running)
            try:
                return next(running_iter)
            except StopIteration:
                return server_running[-1]

        def _fake_predating(_rt: Any, pkg_name: Any, raw_ver: Any) -> bool:
            seen.setdefault("predating_calls", []).append((pkg_name, raw_ver))
            if predating_iter is None:
                return bool(predating)
            try:
                return next(predating_iter)
            except StopIteration:
                return predating[-1]

        def _fake_fetch() -> tuple[int, dict[str, Any], str]:
            seen["events"].append("fetch")
            return (0, post_wait_payload, "")

        def _fake_wait(rt: dict[str, Any] | None, wait_s: float) -> dict[str, Any] | None:
            seen["events"].append("wait")
            seen["wait_s"] = wait_s
            return rt_post

        def _fake_providers(rt: Any, *, server_alive: bool = True, applied_patches: set[str] | None = None) -> Any:
            seen["providers_applied"] = applied_patches
            return t3v.CheckResult("providers", "PASS", "ok")

        def _fake_traces(
            rt: Any,
            *,
            server_alive: bool = True,
            server_healthy: bool = True,
            applied_patches: set[str] | None = None,
        ) -> Any:
            seen["traces_applied"] = applied_patches
            return t3v.CheckResult("traces", "PASS", "ok")

        def _fake_patches(
            *,
            patches_status: Any = None,
            runtime: Any = None,
            expected_raw_ver: str | None = None,
            expected_pkg_ver: str | None = None,
        ) -> Any:
            seen["patches_status"] = patches_status
            seen["patches_expected_raw_ver"] = expected_raw_ver
            seen["patches_expected_pkg_ver"] = expected_pkg_ver
            return t3v.CheckResult("patches", "PASS", "ok")

        def _fake_check_package() -> tuple[Any, str | None, str | None]:
            if check_package_ver_override != "__DEFAULT__":
                return (t3v.CheckResult("package", "WARN", "ambiguous"), None, check_package_ver_override)
            pkgs = seen.get("last_pkgs") or {"t3code-nightly-bin": "0.1.18_nightly.20261222.6600-1"}
            pname, rver = next(iter(pkgs.items()))
            return (
                t3v.CheckResult("package", "PASS", "ok"),
                pname,
                t3v.normalize_pkg_version(rver),
            )

        with tempfile.TemporaryDirectory() as td:
            fake_home = Path(td)
            state_dir = fake_home / "state"
            state_dir.mkdir()
            last_checked_path = state_dir / "last-checked.json"
            if last_checked is not None:
                last_checked_path.write_text(json.dumps(last_checked), encoding="utf-8")
            stdout_buf = io.StringIO()
            patches = [
                mock.patch.object(sys, "argv", argv),
                mock.patch.object(sys, "stdout", stdout_buf),
                mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(fake_home / "xdg-state")}, clear=False),
                mock.patch.object(t3v, "HOME", fake_home),
                mock.patch.object(t3v, "T3_HOME", fake_home / ".t3"),
                mock.patch.object(t3v, "USERDATA", fake_home / "userdata"),
                mock.patch.object(t3v, "STATE_DIR", state_dir),
                mock.patch.object(t3v, "LOCK_FILE", state_dir / "run.lock"),
                mock.patch.object(t3v, "PACMAN_DB_LOCK", fake_home / "db.lck"),
                mock.patch.object(t3v, "LAST_CHECKED_FILE", last_checked_path),
                mock.patch.object(t3v, "LAST_REPORT_TXT", state_dir / "last-report.txt"),
                mock.patch.object(t3v, "LAST_REPORT_JSON", state_dir / "last-report.json"),
                mock.patch.object(t3v, "LAST_HARNESS_NOTIFY_FILE", state_dir / "last-harness-notify.json"),
                mock.patch.object(t3v, "read_probe_env_assignments", return_value=[]),
                mock.patch.object(t3v, "read_runtime_probe_env", return_value=({}, "env_config")),
                mock.patch.object(t3v, "is_patches_lock_held", return_value=False),
                mock.patch.object(t3v, "_fallback_harness_notify"),
                mock.patch.object(
                    t3v,
                    "run_cmd",
                    side_effect=AssertionError("unexpected real subprocess call in unit test"),
                ),
                mock.patch.object(t3v, "get_installed_packages", side_effect=_fake_pkgs),
                mock.patch.object(t3v, "get_server_runtime", return_value=rt_init),
                mock.patch.object(t3v, "is_server_running", side_effect=_fake_running),
                mock.patch.object(t3v, "is_server_predating_package", side_effect=_fake_predating),
                mock.patch.object(t3v, "fetch_patches_status", side_effect=_fake_fetch),
                mock.patch.object(t3v, "maybe_wait_for_startup", side_effect=_fake_wait),
                mock.patch.object(t3v, "check_package", side_effect=_fake_check_package),
                mock.patch.object(t3v, "check_cli", return_value=t3v.CheckResult("cli", "PASS", "ok")),
                mock.patch.object(t3v, "check_server", return_value=t3v.CheckResult("server", "PASS", "ok")),
                mock.patch.object(t3v, "check_database", return_value=t3v.CheckResult("database", "PASS", "ok")),
                mock.patch.object(t3v, "check_settings", return_value=t3v.CheckResult("settings", "PASS", "ok")),
                mock.patch.object(t3v, "check_providers", side_effect=_fake_providers),
                mock.patch.object(t3v, "check_traces", side_effect=_fake_traces),
                mock.patch.object(t3v, "check_integrations", return_value=t3v.CheckResult("integrations", "PASS", "ok")),
                mock.patch.object(t3v, "check_skills", return_value=t3v.CheckResult("skills", "PASS", "ok")),
                mock.patch.object(t3v, "check_patches", side_effect=_fake_patches),
                mock.patch.object(t3v, "send_notification"),
            ]
            with contextlib.ExitStack() as stack:
                for p in patches:
                    stack.enter_context(p)
                rc = t3v.main()
        return rc, seen

    def test_single_deferred_patches_fetch_across_modes_and_early_exits(self) -> None:
        # 1. --on-update (default wait), --on-update --wait-startup 0, and --wait-startup 5 --no-state:
        #    fetch_patches_status runs ONCE, strictly AFTER maybe_wait_for_startup (zero real subprocesses).
        for argv in (
            ["t3-verify", "--on-update"],
            ["t3-verify", "--on-update", "--wait-startup", "0"],
            ["t3-verify", "--wait-startup", "5", "--no-state"],
        ):
            rc, seen = self._run_main(argv)
            self.assertEqual(rc, 0, f"Unexpected rc for {argv}: {rc}")
            self.assertEqual(seen["events"], ["wait", "fetch"], f"Expected wait->fetch for {argv}, got {seen['events']}")
            self.assertEqual(seen["providers_applied"], {"pr-50251"})
            self.assertEqual(seen["traces_applied"], {"pr-50251"})
            self.assertIsNone(seen["patches_status"][1]["active_sync"])
            if argv == ["t3-verify", "--on-update"]:
                # Uses PROVIDER_HEALTH_PROBE_DEFAULT_S (antigravity=90s -> min(115, 90+45) = 115s).
                self.assertEqual(seen["wait_s"], 115.0)

        # 2. Plain, --fix, and --no-state: single fetch_patches_status, no wait.
        for argv in (["t3-verify"], ["t3-verify", "--fix"], ["t3-verify", "--no-state"]):
            rc, seen = self._run_main(argv)
            self.assertEqual(rc, 0, f"Unexpected rc for {argv}: {rc}")
            self.assertEqual(seen["events"], ["fetch"], f"Expected single fetch for {argv}, got {seen['events']}")

        # 3. --on-update early exits (stopped server, LAST_CHECKED PASS, post-wait stop) make ZERO fetch calls.
        rc_stop, seen_stop = self._run_main(["t3-verify", "--on-update"], server_running=False)
        self.assertEqual(rc_stop, 0)
        self.assertEqual(seen_stop["events"], [])

        rc_cached, seen_cached = self._run_main(
            ["t3-verify", "--on-update"],
            last_checked={
                "pkg_ver": "0.1.18-nightly.20261222.6600",
                "raw_ver": "0.1.18_nightly.20261222.6600-1",
                "server_ver": "0.1.18-nightly.20261222.6600",
                "overall": "PASS",
            },
        )
        self.assertEqual(rc_cached, 0)
        self.assertEqual(seen_cached["events"], [])

        rc_post_stop, seen_post_stop = self._run_main(
            ["t3-verify", "--on-update"], server_running=[True, False]
        )
        self.assertEqual(rc_post_stop, 0)
        self.assertEqual(seen_post_stop["events"], ["wait"])

    def test_wait_startup_refreshes_pkg_and_fails_closed_on_predating_or_missing_versions(self) -> None:
        # 1. Package upgrade during --wait-startup while older server PID stays alive:
        #    check_providers and check_traces MUST receive applied_patches=None; check_patches still gets patches_status.
        rc, seen = self._run_main(
            ["t3-verify", "--wait-startup", "5", "--no-state"],
            packages_seq=[
                {"t3code-nightly-bin": "0.1.18_nightly.20261222.6600-1"},
                {"t3code-nightly-bin": "0.1.18_nightly.20261222.6600-2"},
            ],
            predating=True,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(seen["events"], ["wait", "fetch"])
        self.assertIsNone(seen["providers_applied"])
        self.assertIsNone(seen["traces_applied"])
        self.assertIsNotNone(seen["patches_status"][1])
        self.assertIn(("t3code-nightly-bin", "0.1.18_nightly.20261222.6600-2"), seen["predating_calls"])

        # 2. Missing serverVersion or missing/ambiguous pkg_ver MUST fail closed (applied_patches=None)!
        rc_nosv, seen_nosv = self._run_main(
            ["t3-verify", "--no-state"],
            runtime_initial={"pid": 4082, "startedAt": "2026-12-22T01:46:27.206Z"},
        )
        self.assertEqual(rc_nosv, 0)
        self.assertIsNone(seen_nosv["providers_applied"])
        self.assertIsNone(seen_nosv["traces_applied"])

        rc_nopkg, seen_nopkg = self._run_main(
            ["t3-verify", "--no-state"],
            check_package_ver_override=None,
        )
        self.assertEqual(rc_nopkg, 2)
        self.assertIsNone(seen_nopkg["providers_applied"])
        self.assertIsNone(seen_nopkg["traces_applied"])


class TestRound5Hardening(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.fake_home = self.root / "home"
        self.t3_home = self.fake_home / ".t3"
        self.userdata = self.t3_home / "userdata"
        self.caches = self.t3_home / "caches"
        self.userdata.mkdir(parents=True)
        self.caches.mkdir(parents=True)
        (self.fake_home / ".local/bin").mkdir(parents=True)
        t3v._DOCTOR_RUN_CACHE.clear()

    def tearDown(self) -> None:
        t3v._DOCTOR_RUN_CACHE.clear()
        self._tmp.cleanup()

    def test_cached_doctor_base_dir_multiline_rejection_and_database_guards(self) -> None:
        t3_bin = self.fake_home / ".local/bin/t3"
        t3_bin.write_text("#!/bin/sh\n", encoding="utf-8")
        os.chmod(t3_bin, 0o755)
        (self.userdata / "settings.json").write_text(
            json.dumps({
                "providerInstances": {
                    "opencode": {
                        "driver": "opencode",
                        "environment": [{"name": "T3CODE_OPENCODE_PROBE_TIMEOUT_MS", "value": "60000"}],
                    }
                }
            }),
            encoding="utf-8",
        )
        db_file = self.userdata / "statev2.sqlite"
        con = t3v.sqlite3.connect(str(db_file))
        try:
            con.execute("CREATE TABLE projection_projects (project_id ANY, title TEXT, deleted_at TEXT)")
            con.execute("INSERT INTO projection_projects VALUES (NULL, 'bad1', NULL), (42, 'bad2', NULL)")
            con.commit()
        finally:
            con.close()

        # Multi-line rejection block at rc=1 with sensitive quoted literal -> cached across database, settings, and overlay!
        doc_out = (
            f"Settings file rejected: {self.userdata / 'settings.json'}\n"
            "  T3 Code is using default settings and cannot save changes until this file is fixed:\n"
            '  Expected string, got "SECRET_API_KEY_999" at ["observability"]["otlpTracesUrl"]\n'
            "Database check failed: lock error\n"
        )
        calls: list[list[str]] = []

        def _fake_run_cmd(cmd: list[str], timeout: float = 20.0) -> tuple[int, str, str]:
            calls.append(cmd)
            return (1, doc_out, "")

        with (
            mock.patch.object(t3v, "HOME", self.fake_home),
            mock.patch.object(t3v, "T3_HOME", self.t3_home),
            mock.patch.object(t3v, "USERDATA", self.userdata),
            mock.patch.object(t3v, "OPENCODE_DB", self.root / "missing-oc.db"),
            mock.patch.object(t3v, "run_cmd", side_effect=_fake_run_cmd),
            mock.patch.object(t3v, "read_runtime_probe_env", return_value=({}, "server_proc")),
        ):
            db_res = t3v.check_database(server_alive=True)
            set_res = t3v.check_settings()
            timeout_s = t3v.read_server_probe_timeout_s(
                {"pid": 1}, "opencode", 5.0, applied_patches={"local-opencode-cold-start"}, probe_kind="health"
            )

        # Doctor invoked ONCE with --base-dir str(T3_HOME) and shared by all 3 callers!
        self.assertEqual(len(calls), 1)
        self.assertIn("--base-dir", calls[0])
        self.assertIn(str(self.t3_home), calls[0])
        self.assertEqual(db_res.status, "FAIL")
        self.assertIn('Expected string, got "<redacted>" at ["observability"]["otlpTracesUrl"]', db_res.summary)
        self.assertNotIn("SECRET_API_KEY_999", db_res.summary)
        self.assertEqual(set_res.status, "FAIL")
        self.assertIn("t3 doctor rejected settings.json:", set_res.summary)
        self.assertNotIn("SECRET_API_KEY_999", set_res.summary)
        self.assertEqual(timeout_s, 5.0)

        # Stopped server + oversized opencode.db -> summary MUST report oversized opencode.db (not "Skipped live RPC check")!
        oc_db = self.root / "opencode.db"
        oc_db.write_bytes(b"x")
        fake_st = os.stat_result((0o100644, 1, 1, 1, 0, 0, t3v.OPENCODE_DB_WARN_BYTES + 1024, 0, 0, 0))
        real_stat = Path.stat

        def _fake_stat(p: Path, *a: Any, **k: Any) -> Any:
            if p == oc_db:
                return fake_st
            return real_stat(p, *a, **k)

        with (
            mock.patch.object(t3v, "HOME", self.fake_home),
            mock.patch.object(t3v, "T3_HOME", self.t3_home),
            mock.patch.object(t3v, "USERDATA", self.userdata),
            mock.patch.object(t3v, "OPENCODE_DB", oc_db),
            mock.patch.object(t3v, "run_cmd", return_value=(0, "OK", "")),
            mock.patch.object(Path, "stat", _fake_stat),
        ):
            res_big_oc = t3v.check_database(server_alive=False)
        self.assertEqual(res_big_oc.status, "WARN")
        self.assertIn("opencode.db is", res_big_oc.summary)
        self.assertTrue(res_big_oc.details[-1].startswith("Skipped live RPC check"))

        # Vanished OPENCODE_DB TOCTOU stat() OSError handled cleanly without crash.
        def _boom_stat(p: Path, *a: Any, **k: Any) -> Any:
            if p == oc_db:
                raise FileNotFoundError("vanished")
            return real_stat(p, *a, **k)

        with (
            mock.patch.object(t3v, "HOME", self.fake_home),
            mock.patch.object(t3v, "T3_HOME", self.t3_home),
            mock.patch.object(t3v, "USERDATA", self.userdata),
            mock.patch.object(t3v, "OPENCODE_DB", oc_db),
            mock.patch.object(t3v, "run_cmd", return_value=(0, "OK", "")),
            mock.patch.object(Path, "stat", _boom_stat),
        ):
            res_toctou = t3v.check_database(server_alive=False)
        self.assertEqual(res_toctou.status, "PASS")

    def test_double_bom_and_nested_server_settings_validators(self) -> None:
        settings_path = self.userdata / "settings.json"
        # 1x BOM & 2x BOM parse cleanly; 3x BOM fails (exact Node TextDecoder + fromLenientJson parity).
        settings_path.write_bytes(b"\xef\xbb\xbf{\"enableDeviceSupport\": true}\n")
        self.assertEqual(t3v._read_lenient_json(settings_path), {"enableDeviceSupport": True})
        settings_path.write_bytes(b"\xef\xbb\xbf\xef\xbb\xbf{\"enableDeviceSupport\": true}\n")
        self.assertEqual(t3v._read_lenient_json(settings_path), {"enableDeviceSupport": True})
        settings_path.write_bytes(b"\xef\xbb\xbf\xef\xbb\xbf\xef\xbb\xbf{\"enableDeviceSupport\": true}\n")
        with self.assertRaises(json.JSONDecodeError):
            t3v._read_lenient_json(settings_path)

        # All 9 nested invalid payloads rejected (incl. speech uniqueness & ModelSelection options list); valid rich counterparts accepted.
        invalid_nested = [
            {"cloudSpeechCredentials": {"openai": 123}},
            {"favorites": [{}]},
            {"speechProjectCustomWords": [{}]},
            {"speechProjectCustomWords": [{"term": "T3Code", "aliases": ["t3code"]}]},
            {"speechProjectCustomWords": [{"term": "caf\u00e9", "aliases": ["cafe\u0301"]}]},
            {"speechProjectCustomWords": [{"term": "T3Code", "aliases": []}, {"term": " t3code ", "aliases": []}]},
            {"snoozePresets": [{}]},
            {"codexMcpToolApprovals": [{}]},
            {"observability": {"otlpTracesUrl": 123}},
            {"sourceControlWritingStyle": {"mode": "bogus"}},
            {"defaultProjectScripts": [{}]},
            {"defaultModelSelection": {}},
            {"defaultModelSelection": {"instanceId": "codex", "model": "gpt-6-luna", "options": [123]}},
            {"defaultModelSelection": {"instanceId": "codex", "model": "gpt-6-luna", "options": [{"id": "", "value": "high"}]}},
            {"defaultModelSelection": {"instanceId": "codex", "model": "gpt-6-luna", "options": [{"id": "reasoningEffort", "value": 123}]}},
            {"defaultModelSelection": {"instanceId": "codex", "model": "gpt-6-luna", "options": [{"id": "reasoningEffort", "value": "   "}]}},
            {"textGenerationModelSelection": {"model": "gpt-6"}},
        ]
        for bad_obj in invalid_nested:
            errs = t3v._validate_known_server_settings_siblings(bad_obj)
            self.assertTrue(errs, f"Expected sibling validation failure for {bad_obj!r}")

        valid_nested = {
            "cloudSpeechCredentials": {"openai": "sk-ok", "xai": {"provider": "keychain", "reference": "x"}},
            "favorites": [{"provider": "codex", "model": "gpt-6-luna"}],
            "speechProjectCustomWords": [{"term": "T3Code", "aliases": ["t3"]}],
            "snoozePresets": [{"kind": "after", "minutes": 30}, {"kind": "at", "day": "tomorrow", "time": "09:00"}],
            "codexMcpToolApprovals": [{"projectId": "p1", "instanceId": "codex", "server": "t3-code", "tool": "read"}],
            "observability": {"otlpTracesUrl": "http://127.0.0.1:4318/v1/traces"},
            "sourceControlWritingStyle": {"mode": "conventional_commits", "customInstructions": "", "followChangeRequestTemplates": True},
            "defaultProjectScripts": [{"id": "s1", "name": "Test", "command": "npm test", "icon": "test", "runOnWorktreeCreate": False}],
            "defaultModelSelection": {
                "instanceId": "codex",
                "model": "gpt-6-luna",
                "options": [{"id": "reasoningEffort", "value": "high"}, {"id": "fastMode", "value": True}],
            },
            "textGenerationModelSelection": {
                "provider": "codex",
                "model": "gpt-6-luna",
                "options": {"reasoningEffort": "medium"},
            },
        }
        self.assertEqual(t3v._validate_known_server_settings_siblings(valid_nested), [])

    def test_all_providers_ready_since_and_maybe_wait_for_startup_bounds(self) -> None:
        started_at = datetime(2026, 12, 22, 9, 0, 0, tzinfo=timezone.utc)
        now_utc = started_at + timedelta(seconds=30.0)
        valid_win = {"id": "five_hour", "kind": "session", "label": "Session", "usedPercent": 10}

        class _FrozenDT(datetime):
            @classmethod
            def now(cls, tz: Any = None) -> datetime:
                return now_utc if tz is not None else now_utc.replace(tzinfo=None)

        def _write_ready_all(overrides: dict[str, dict[str, Any]] | None = None) -> None:
            for p in t3v.CORE_PROVIDERS:
                d: dict[str, Any] = {
                    "instanceId": p,
                    "driver": p,
                    "enabled": True,
                    "installed": True,
                    "models": [],
                    "version": "1.0.0",
                    "status": "ready",
                    "auth": {"status": "authenticated"},
                    "checkedAt": (started_at + timedelta(seconds=5.0)).isoformat().replace("+00:00", "Z"),
                }
                if p in t3v.QUOTA_PROVIDERS:
                    d["usageLimits"] = {
                        "checkedAt": (started_at + timedelta(seconds=5.0)).isoformat().replace("+00:00", "Z"),
                        "windows": [valid_win],
                    }
                if overrides and p in overrides:
                    d.update(overrides[p])
                (self.caches / f"{p}.json").write_text(json.dumps(d), encoding="utf-8")

        with mock.patch.object(t3v, "CACHES", self.caches), mock.patch.object(t3v, "datetime", _FrozenDT):
            # zeroSpendCap=True and needsUsageAccess=True with windows=[] MUST return True (no 115s hang!)
            _write_ready_all({
                "claudeAgent": {"usageLimits": {"checkedAt": (started_at + timedelta(seconds=5.0)).isoformat().replace("+00:00", "Z"), "windows": [], "zeroSpendCap": True}},
                "antigravity": {"usageLimits": {"checkedAt": (started_at + timedelta(seconds=5.0)).isoformat().replace("+00:00", "Z"), "windows": [], "needsUsageAccess": True}},
            })
            self.assertTrue(t3v.all_providers_ready_since(started_at))

            # -5s clock tolerance accepted; -6s rejected; future +6s rejected; malformed unavailable:{} rejected!
            _write_ready_all({
                "opencode": {"checkedAt": (started_at - timedelta(seconds=4.5)).isoformat().replace("+00:00", "Z")},
            })
            self.assertTrue(t3v.all_providers_ready_since(started_at))

            _write_ready_all({
                "opencode": {"checkedAt": (now_utc + timedelta(seconds=6.0)).isoformat().replace("+00:00", "Z")},
            })
            self.assertFalse(t3v.all_providers_ready_since(started_at))

            _write_ready_all({
                "opencode": {"usageLimits": {"checkedAt": (started_at + timedelta(seconds=5.0)).isoformat().replace("+00:00", "Z"), "windows": [valid_win], "unavailable": {}}},
            })
            self.assertFalse(t3v.all_providers_ready_since(started_at))

        # maybe_wait_for_startup: NaN returns immediately; future startedAt stops at monotonic deadline!
        future_rt = {"pid": 123, "startedAt": (datetime.now(timezone.utc) + timedelta(hours=5)).isoformat()}
        with mock.patch.object(t3v, "is_server_running", return_value=True):
            self.assertEqual(t3v.maybe_wait_for_startup(future_rt, float("nan")), future_rt)

        mono_vals = iter([100.0, 100.5, 102.5, 105.5])
        sleeps: list[float] = []
        with (
            mock.patch.object(t3v, "is_server_running", return_value=True),
            mock.patch.object(t3v, "get_server_runtime", return_value=future_rt),
            mock.patch.object(t3v.time, "monotonic", side_effect=lambda: next(mono_vals)),
            mock.patch.object(t3v.time, "sleep", side_effect=lambda s: sleeps.append(s)),
        ):
            t3v.maybe_wait_for_startup(future_rt, 5.0)
        self.assertEqual(len(sleeps), 2)
        self.assertTrue(all(s <= 2.0 for s in sleeps))

    def test_state_files_run_cmd_lock_file_and_main_isolation(self) -> None:
        # 1. Non-object server-runtime.json ([]) returns None cleanly.
        (self.userdata / "server-runtime.json").write_text("[]", encoding="utf-8")
        with mock.patch.object(t3v, "USERDATA", self.userdata):
            self.assertIsNone(t3v.get_server_runtime())

        # 2. run_cmd catches PermissionError / ValueError and decodes invalid UTF-8 cleanly.
        non_exec = self.root / "noexec.sh"
        non_exec.write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
        os.chmod(non_exec, 0o644)
        rc_perm, _, err_perm = t3v.run_cmd([str(non_exec)], timeout=5)
        self.assertEqual(rc_perm, 126)
        self.assertTrue(err_perm)
        rc_val, _, _ = t3v.run_cmd(["/bin/echo", "a\x00b"], timeout=5)
        self.assertEqual(rc_val, 126)

        # 3. LOCK_FILE symlink (victim intact!), FIFO (no hang!), and directory + non-dict last-checked.json
        #    + per-check exception isolation + rc == 1 on FAIL + state-write ENOSPC fallback!
        state_dir = self.root / "state"
        state_dir.mkdir()
        victim = self.root / "victim.txt"
        victim.write_text("DO_NOT_TRUNCATE", encoding="utf-8")
        lock_symlink = state_dir / "run.lock"
        lock_symlink.symlink_to(victim)

        def _run_isolated_main(lock_path: Path, *, fail_check: bool = False, explode_check: bool = False, enospc: bool = False) -> tuple[int, str, str]:
            out_buf = io.StringIO()
            err_buf = io.StringIO()
            last_checked = state_dir / "last-checked.json"
            last_checked.write_text("[]", encoding="utf-8")
            patches = [
                mock.patch.object(sys, "argv", ["t3-verify"]),
                mock.patch.object(sys, "stdout", out_buf),
                mock.patch.object(sys, "stderr", err_buf),
                mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(self.root / "xdg")}, clear=False),
                mock.patch.object(t3v, "HOME", self.fake_home),
                mock.patch.object(t3v, "T3_HOME", self.t3_home),
                mock.patch.object(t3v, "USERDATA", self.userdata),
                mock.patch.object(t3v, "STATE_DIR", state_dir),
                mock.patch.object(t3v, "LOCK_FILE", lock_path),
                mock.patch.object(t3v, "LAST_CHECKED_FILE", last_checked),
                mock.patch.object(t3v, "LAST_REPORT_TXT", state_dir / "last-report.txt"),
                mock.patch.object(t3v, "LAST_REPORT_JSON", state_dir / "last-report.json"),
                mock.patch.object(t3v, "get_installed_packages", return_value={"t3code-nightly-bin": "0.1.18_nightly.20261222.6614-1"}),
                mock.patch.object(t3v, "get_server_runtime", return_value=None),
                mock.patch.object(t3v, "is_server_running", return_value=False),
                mock.patch.object(t3v, "fetch_patches_status", return_value=(0, {"patches": []}, "")),
                mock.patch.object(t3v, "check_package", return_value=(t3v.CheckResult("package", "PASS", "ok"), "t3code-nightly-bin", "0.1.18-nightly.20261222.6614")),
                mock.patch.object(t3v, "check_cli", return_value=t3v.CheckResult("cli", "PASS", "ok")),
                mock.patch.object(t3v, "check_server", return_value=t3v.CheckResult("server", "PASS", "ok")),
                mock.patch.object(t3v, "check_database", return_value=t3v.CheckResult("database", "PASS", "ok")),
                mock.patch.object(t3v, "check_settings", side_effect=(RuntimeError("boom") if explode_check else None), return_value=t3v.CheckResult("settings", "FAIL" if fail_check else "PASS", "bad" if fail_check else "ok")),
                mock.patch.object(t3v, "check_providers", return_value=t3v.CheckResult("providers", "PASS", "ok")),
                mock.patch.object(t3v, "check_traces", return_value=t3v.CheckResult("traces", "PASS", "ok")),
                mock.patch.object(t3v, "check_integrations", return_value=t3v.CheckResult("integrations", "PASS", "ok")),
                mock.patch.object(t3v, "check_skills", return_value=t3v.CheckResult("skills", "PASS", "ok")),
                mock.patch.object(t3v, "check_patches", return_value=t3v.CheckResult("patches", "PASS", "ok")),
                mock.patch.object(t3v, "_write_text_atomic", side_effect=(OSError(errno.ENOSPC, "No space left") if enospc else t3v._write_text_atomic)),
            ]
            with contextlib.ExitStack() as stack:
                for p in patches:
                    stack.enter_context(p)
                rc = t3v.main()
            return rc, out_buf.getvalue(), err_buf.getvalue()

        # Symlink lock -> victim untouched, checks STILL run, rc==1 on FAIL!
        rc_sym, out_sym, err_sym = _run_isolated_main(lock_symlink, fail_check=True)
        self.assertEqual(rc_sym, 1)
        self.assertEqual(victim.read_text(encoding="utf-8"), "DO_NOT_TRUNCATE")
        self.assertIn("continuing without writing state", err_sym)
        self.assertIn("T3 Code Healthcheck — FAIL", out_sym)

        # FIFO lock -> non-blocking fail + checks still run!
        lock_fifo = state_dir / "fifo.lock"
        os.mkfifo(lock_fifo)
        rc_fifo, out_fifo, err_fifo = _run_isolated_main(lock_fifo, explode_check=True)
        self.assertEqual(rc_fifo, 1)
        self.assertIn("Internal check error: RuntimeError: boom", out_fifo)
        self.assertIn("continuing without writing state", err_fifo)

        # Directory lock -> checks still run!
        lock_dir = state_dir / "dir.lock"
        lock_dir.mkdir()
        rc_dir, out_dir, err_dir = _run_isolated_main(lock_dir)
        self.assertEqual(rc_dir, 0)
        self.assertIn("T3 Code Healthcheck — PASS", out_dir)
        self.assertIn("continuing without writing state", err_dir)

        # ENOSPC on state write -> warning on stderr, stdout report STILL printed!
        rc_spc, out_spc, err_spc = _run_isolated_main(state_dir / "ok.lock", enospc=True)
        self.assertEqual(rc_spc, 0)
        self.assertIn("T3 Code Healthcheck — PASS", out_spc)
        self.assertIn("could not write state files", err_spc)

        # --wait-startup nan rejected by argparse cleanly.
        with mock.patch.object(sys, "argv", ["t3-verify", "--wait-startup", "nan", "--no-state"]), mock.patch.object(sys, "stderr", io.StringIO()):
            with self.assertRaises(SystemExit) as cm:
                t3v.main()
            self.assertNotEqual(cm.exception.code, 0)

    def test_fix_refuses_regular_files_cli_version_boundary_skills_patches_and_redaction(self) -> None:
        # 1. _relink_symlink_safely refuses ALL regular files (including 0-byte, preventing concurrent-save races)
        #    and swaps existing symlinks atomically.
        target = self.root / "target.md"
        target.write_text("canonical\n", encoding="utf-8")
        user_file = self.root / "CLAUDE.md"
        user_file.write_text("precious user notes\n", encoding="utf-8")
        ok_reg, err_reg = t3v._relink_symlink_safely(user_file, target)
        self.assertFalse(ok_reg)
        self.assertIn("Refusing to overwrite regular file", err_reg)
        self.assertEqual(user_file.read_text(encoding="utf-8"), "precious user notes\n")

        empty_file = self.root / "EMPTY.md"
        empty_file.write_text("", encoding="utf-8")
        ok_empty, err_empty = t3v._relink_symlink_safely(empty_file, target)
        self.assertFalse(ok_empty)
        self.assertIn("Refusing to overwrite regular file", err_empty)
        self.assertFalse(empty_file.is_symlink())
        self.assertTrue(empty_file.is_file())

        # 2. check_cli version boundary: matches v0.1.18-nightly.20261222.6614, rejects ...66140 & 10.1.18-...!
        shim = self.t3_home / "bin/t3"
        shim.parent.mkdir(parents=True, exist_ok=True)
        fake_app = self.root / "app-bin"
        fake_app.write_text("#!/bin/sh\n", encoding="utf-8")
        os.chmod(fake_app, 0o755)
        shim.write_text(f"#!/bin/sh\napp='{fake_app}'\n", encoding="utf-8")
        os.chmod(shim, 0o755)
        local_t3 = self.fake_home / ".local/bin/t3"
        local_t3.symlink_to(shim)
        (self.fake_home / ".local/bin/t3code").symlink_to("/usr/bin/t3code-nightly")
        for cli_out, exp_status in (
            ("t3 v0.1.18-nightly.20261222.6614", "PASS"),
            ("t3 0.1.18-nightly.20261222.6614", "PASS"),
            ("v0.1.18-nightly.20261222.6614", "PASS"),
            ("0.1.18-nightly.20261222.6614", "PASS"),
            ("t3 v0.1.18-nightly.20261222.6614 (linux)", "PASS"),
            ("t3 dev0.1.18-nightly.20261222.6614", "FAIL"),
            ("t3 v0.1.18-nightly.20261222.66140", "FAIL"),
            ("t3 v10.1.18-nightly.20261222.6614", "FAIL"),
        ):
            with (
                mock.patch.object(t3v, "HOME", self.fake_home),
                mock.patch.object(t3v, "T3_HOME", self.t3_home),
                mock.patch.object(t3v, "run_cmd", return_value=(0, cli_out, "")),
            ):
                res_cli = t3v.check_cli("t3code-nightly-bin", "0.1.18-nightly.20261222.6614", do_fix=False)
            self.assertEqual(res_cli.status, exp_status, f"cli_out={cli_out!r} -> {res_cli}")

        # 3. check_skills rejects {}, {"codex": 123}, {"codex": {"missing_from_hermes": "oops"}}; accepts live schema!
        fake_curator = self.root / "skill_curator.py"
        fake_curator.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
        for bad_skills in ("{}", '{"codex": 123}', '{"codex": {"missing_from_hermes": "oops"}}', '{"hermes_user_count": 64}'):
            with (
                mock.patch.object(t3v, "SKILL_CURATOR", fake_curator),
                mock.patch.object(t3v, "run_cmd", return_value=(0, bad_skills, "")),
            ):
                res_sk = t3v.check_skills()
            self.assertEqual(res_sk.status, "WARN", f"Expected WARN for skills={bad_skills!r}, got {res_sk}")

        good_skills = json.dumps({
            "hermes_user_count": 64,
            "antigravity": {"count": 68, "missing_from_hermes": [], "content_drift_vs_hermes": [], "oversized_gt_24kb": []},
        })
        with (
            mock.patch.object(t3v, "SKILL_CURATOR", fake_curator),
            mock.patch.object(t3v, "run_cmd", return_value=(0, good_skills, "")),
        ):
            self.assertEqual(t3v.check_skills().status, "PASS")

        # 4. check_patches: 0-enabled with tamper/parked/last_error/missing patches MUST WARN; raw dict values redacted!
        patches_bin = self.fake_home / ".local/bin/t3-patches"
        patches_bin.write_text("#!/bin/sh\n", encoding="utf-8")
        for zero_alert_payload, expected_frag in (
            ({}, "missing patches list"),
            ({"patches": [], "parked": [{"id": {"apiKey": "SECRET_PARKED"}}]}, "1 parked"),
            ({"patches": [], "last_error": {"error": {"apiKey": "SECRET_ERR"}}}, "last background rebuild error"),
            ({"patches": [], "latest_autofix_report": {"overall_status": "tamper_abort", "tamper_mutations": [{"secret": "SECRET_MUT"}]}}, "tamper guard alert"),
        ):
            with (
                mock.patch.object(t3v, "HOME", self.fake_home),
                mock.patch.object(t3v, "is_patches_lock_held", return_value=False),
                mock.patch.object(t3v, "is_autofix_lock_held", return_value=False),
            ):
                res_p0 = t3v.check_patches(patches_status=(0, zero_alert_payload, ""), runtime=None)
            self.assertEqual(res_p0.status, "WARN", f"{zero_alert_payload!r} -> {res_p0}")
            self.assertIn(expected_frag, res_p0.summary)
            joined_p0 = res_p0.summary + "\n" + "\n".join(res_p0.details)
            self.assertNotIn("SECRET_PARKED", joined_p0)
            self.assertNotIn("SECRET_ERR", joined_p0)
            self.assertNotIn("SECRET_MUT", joined_p0)

        # 5. Raw dict redaction in _parse_validated_usage_limits & check_providers message!
        kind, _info, err_detail = t3v._parse_validated_usage_limits({
            "usageLimits": {
                "checkedAt": "2026-12-22T09:00:00Z",
                "windows": [],
                "unavailable": {"reason": "probeFailed", "message": {"apiKey": "SECRET_UL_MSG"}},
            }
        })
        self.assertEqual(kind, "malformed")
        self.assertNotIn("SECRET_UL_MSG", err_detail)
        self.assertIn("<dict>", err_detail)

        kind2, _info2, err_detail2 = t3v._parse_validated_usage_limits({
            "usageLimits": {
                "checkedAt": "2026-12-22T09:00:00Z",
                "windows": [],
                "unavailable": [{"apiKey": "SECRET_UL_LIST"}],
            }
        })
        self.assertEqual(kind2, "malformed")
        self.assertNotIn("SECRET_UL_LIST", err_detail2)
        self.assertIn("<list>", err_detail2)

        # 6. Raw dict/list redaction in _format_chain_entries, _format_active_autofix, and check_patches active_sync!
        chain_out = t3v._format_chain_entries([
            {"backend": "codex", "model": "gpt-6", "outcome": {"secret": "SECRET_CHAIN_OUT"}},
            {"backend": "claude", "status": ["SECRET_CHAIN_STAT"]},
        ])
        self.assertNotIn("SECRET_CHAIN_OUT", chain_out)
        self.assertNotIn("SECRET_CHAIN_STAT", chain_out)
        self.assertIn("codex/gpt-6(<dict>)", chain_out)
        self.assertIn("claude(<list>)", chain_out)

        af_lbl, _ = t3v._format_active_autofix({
            "service": {"k": "SECRET_AF_SVC"},
            "pid": {"k": "SECRET_AF_PID"},
            "current_target": {"k": "SECRET_AF_TARGET"},
            "phase": ["SECRET_AF_PHASE"],
            "attempt": True,
            "chain_index": True,
        })
        for tok in ("SECRET_AF_SVC", "SECRET_AF_PID", "SECRET_AF_TARGET", "SECRET_AF_PHASE", "fallback #True"):
            self.assertNotIn(tok, af_lbl, f"Secret/bool leaked in active_autofix label: {af_lbl!r}")
        self.assertIn("<dict>", af_lbl)
        self.assertIn("<list>", af_lbl)

        sync_payload = {
            "patches": [{"id": "p1", "enabled": True, "applied": False}],
            "active_sync": {"mode": {"k": "SECRET_SYNC_MODE"}, "pid": {"k": "SECRET_SYNC_PID"}},
        }
        with (
            mock.patch.object(t3v, "HOME", self.fake_home),
            mock.patch.object(t3v, "is_patches_lock_held", return_value=False),
            mock.patch.object(t3v, "is_autofix_lock_held", return_value=False),
        ):
            res_sync = t3v.check_patches(patches_status=(0, sync_payload, ""), runtime=None)
        joined_sync = res_sync.summary + "\n" + "\n".join(res_sync.details)
        self.assertEqual(res_sync.status, "WARN")
        self.assertNotIn("SECRET_SYNC_MODE", joined_sync)
        self.assertNotIn("SECRET_SYNC_PID", joined_sync)
        self.assertIn("t3-patches <dict> running", joined_sync)

    def test_mid_number_torn_timestamp_latches_closed_for_oc_dm_and_auth499(self) -> None:
        started_at = datetime(2026, 12, 22, 9, 0, 0, tzinfo=timezone.utc)
        cutoff_ns = int(started_at.timestamp() * 1_000_000_000)
        pre_ns = cutoff_ns - 60_000_000_000
        in_start = cutoff_ns + 5_000_000_000

        # Direct unit checks for mid-number tears followed by NUL, whitespace+NUL, brace, quote, or EOL.
        for torn_line in (
            '{"type":"effect-span","endTimeUnixNano": 17979\x00\x00{"type":"effect-span"}',
            '{"type":"effect-span","endTimeUnixNano": 17979   \x00\x00{"type":"effect-span"}',
            '{"type":"effect-span","endTimeUnixNano": 17979{"type":"effect-span"}',
            '{"type":"effect-span","endTimeUnixNano": 17979"foo":1}',
            '{"type":"effect-span","endTimeUnixNano": 17979',
            '{"type":"effect-span","endTimeUnixNano": 17979e+15\x00',
            '{"type":"effect-span","endTimeUnixNano": "17979"\x00',
        ):
            self.assertTrue(
                t3v._corrupt_line_has_in_session_end_ns(torn_line, cutoff_ns),
                f"Mid-number tear MUST fail closed: {torn_line!r}",
            )
        # Complete pre-session timestamp followed by valid JSON delimiter still clears as pre-session.
        self.assertFalse(
            t3v._corrupt_line_has_in_session_end_ns(
                f'{{"type":"effect-span","endTimeUnixNano": {pre_ns}, "broken": ',
                cutoff_ns,
            )
        )

        # E2E #1: oc_dm suppression passes cleanly without torn line, and MUST fail closed (WARN) with [torn_17979_nul + pre_span, pre_span].
        logs_dir = self.userdata / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        pre_span = _make_span(
            "pre.ok",
            trace_id="pre-t",
            span_id="pre-s",
            end_ns=pre_ns,
            duration_ms=1.0,
        )
        torn_nul_pre = '{"type":"effect-span","endTimeUnixNano": 17979\x00\x00' + pre_span
        oc_parent = _make_span(
            "OpenCodeServerOwner.withServer",
            trace_id="oc-t",
            span_id="oc-parent",
            end_ns=in_start + 2_000_000_000,
            duration_ms=2000.0,
        )
        oc_dm = _make_span(
            "GET /api/model/default",
            tag="Interrupted",
            cause=t3v.WS_SUBSCRIBE_INTERRUPT_MARKER,
            trace_id="oc-t",
            span_id="oc-child",
            parent_span_id="oc-parent",
            end_ns=in_start + 1_100_000_000,
            duration_ms=1000.0,
            attributes={"http.request.method": "GET", "url.path": "/api/model/default"},
        )
        runtime = {"pid": 123, "startedAt": started_at.isoformat().replace("+00:00", "Z")}

        def _run_tr(lines: list[str]) -> t3v.CheckResult:
            (logs_dir / "server.trace.ndjson").write_text("\n".join(lines) + "\n", encoding="utf-8")
            with (
                mock.patch.object(t3v, "HOME", self.fake_home),
                mock.patch.object(t3v, "T3_HOME", self.t3_home),
                mock.patch.object(t3v, "USERDATA", self.userdata),
                mock.patch.object(t3v, "LOGS", logs_dir),
                mock.patch.object(t3v, "CACHES", self.caches),
                mock.patch.object(t3v, "read_runtime_probe_env", return_value=({}, "server_proc")),
            ):
                return t3v.check_traces(runtime, applied_patches=set())

        # Positive control: without torn line, oc_dm is cleanly suppressed (PASS).
        self.assertEqual(_run_tr([pre_span, oc_parent, oc_dm]).status, "PASS")
        # With torn mid-number timestamp + trailing pre_span, oc_dm MUST NOT be suppressed (WARN).
        res_oc = _run_tr([torn_nul_pre, pre_span, oc_parent, oc_dm])
        self.assertEqual(res_oc.status, "WARN", f"Torn mid-number timestamp must prevent oc_dm suppression: {res_oc}")
        self.assertTrue(any("/api/model/default" in d for d in res_oc.details), f"Got {res_oc.details}")

        # E2E #2: auth499 cold-start recovery passes without torn line, and MUST fail closed (WARN) with [torn_17979_nul + pre_span, pre_span].
        auth_root_499 = _make_span(
            "GET",
            tag="Interrupted",
            cause=t3v.WS_SUBSCRIBE_INTERRUPT_MARKER,
            trace_id="auth-t",
            span_id="auth-root-1",
            end_ns=in_start + 200_000_000,
            duration_ms=200.0,
            attributes={
                "http.request.method": "GET",
                "url.path": "/api/auth/session",
                "http.response.status_code": 499,
            },
        )
        auth_child_int = _make_span(
            "environment.auth.session",
            tag="Interrupted",
            cause=t3v.WS_SUBSCRIBE_INTERRUPT_MARKER,
            trace_id="auth-t",
            span_id="auth-child-1",
            parent_span_id="auth-root-1",
            end_ns=in_start + 190_000_000,
            duration_ms=180.0,
        )
        auth_rec = _make_span(
            "environment.auth.session",
            tag="Success",
            trace_id="auth-t",
            span_id="auth-root-2",
            end_ns=in_start + 400_000_000,
            duration_ms=100.0,
        )
        # Positive control: without torn line, auth499 recovers cleanly (PASS).
        self.assertEqual(_run_tr([pre_span, auth_root_499, auth_child_int, auth_rec]).status, "PASS")
        # With torn mid-number timestamp + trailing pre_span, auth499 MUST NOT be suppressed (WARN).
        res_auth = _run_tr([torn_nul_pre, pre_span, auth_root_499, auth_child_int, auth_rec])
        self.assertEqual(res_auth.status, "WARN", f"Torn mid-number timestamp must prevent auth499 suppression: {res_auth}")
        self.assertTrue(any("environment.auth.session" in d for d in res_auth.details), f"Got {res_auth.details}")

        # DS-4: Truncated timestamp prefix followed by valid JSON delimiter (e.g. 1797944767,) MUST also fail closed!
        for implausible_line in (
            '{"type":"effect-span","endTimeUnixNano": 1797944767, "traceId":BROKEN}',
            '{"type":"effect-span","endTimeUnixNano": 0, "traceId":BROKEN}',
            '{"type":"effect-span","endTimeUnixNano": 1.0e10, "traceId":BROKEN}',
            '{"type":"effect-span","endTimeUnixNano": -5, "traceId":BROKEN}',
        ):
            self.assertTrue(
                t3v._corrupt_line_has_in_session_end_ns(implausible_line, cutoff_ns),
                f"Implausible/truncated prefix MUST fail closed: {implausible_line!r}",
            )
        torn_prefix_delim = '{"type":"effect-span","endTimeUnixNano": 1797944767, "traceId":BROKEN}'
        res_oc_ds4 = _run_tr([torn_prefix_delim, pre_span, oc_parent, oc_dm])
        self.assertEqual(res_oc_ds4.status, "WARN", f"DS-4 prefix+delim must prevent oc_dm suppression: {res_oc_ds4}")
        res_auth_ds4 = _run_tr([torn_prefix_delim, pre_span, auth_root_499, auth_child_int, auth_rec])
        self.assertEqual(res_auth_ds4.status, "WARN", f"DS-4 prefix+delim must prevent auth499 suppression: {res_auth_ds4}")

    def test_round55_future_opencode_cache_usage_windows_and_ready_since_mutants(self) -> None:
        started_at = datetime(2026, 12, 22, 9, 0, 0, tzinfo=timezone.utc)
        now_utc = started_at + timedelta(seconds=60.0)
        cutoff_ns = int(started_at.timestamp() * 1_000_000_000)

        class _FrozenDT(datetime):
            @classmethod
            def now(cls, tz: Any = None) -> datetime:
                return now_utc if tz is not None else now_utc.replace(tzinfo=None)

        # 1. #56: check_traces OpenCode cache recovery MUST reject future checkedAt (2099-01-01T00:00:00Z).
        logs_dir = self.userdata / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        oc_timeout_span = _make_span(
            "GET",
            tag="Interrupted",
            cause=f"{t3v.WS_SUBSCRIBE_INTERRUPT_MARKER}\n    at OpenCode2Client.usageLimits",
            trace_id="oc-ul-t",
            span_id="oc-ul-s",
            end_ns=cutoff_ns + 20_000_000_000,
            duration_ms=5000.0,
            attributes={"http.request.method": "GET", "url.path": "/api/experimental/usage/limits"},
        )
        (logs_dir / "server.trace.ndjson").write_text(oc_timeout_span + "\n", encoding="utf-8")
        runtime = {"pid": 123, "startedAt": started_at.isoformat().replace("+00:00", "Z")}
        valid_win = {"id": "five_hour", "kind": "session", "label": "Session", "usedPercent": 10}

        def _run_oc_tr(checked_at_iso: str) -> t3v.CheckResult:
            (self.caches / "opencode.json").write_text(
                json.dumps({
                    "instanceId": "opencode",
                    "driver": "opencode",
                    "enabled": True,
                    "installed": True,
                    "models": [],
                    "version": "2.6.6",
                    "status": "ready",
                    "auth": {"status": "authenticated"},
                    "checkedAt": checked_at_iso,
                    "usageLimits": {"checkedAt": checked_at_iso, "windows": [valid_win]},
                }),
                encoding="utf-8",
            )
            with (
                mock.patch.object(t3v, "HOME", self.fake_home),
                mock.patch.object(t3v, "T3_HOME", self.t3_home),
                mock.patch.object(t3v, "USERDATA", self.userdata),
                mock.patch.object(t3v, "LOGS", logs_dir),
                mock.patch.object(t3v, "CACHES", self.caches),
                mock.patch.object(t3v, "datetime", _FrozenDT),
                mock.patch.object(t3v, "read_runtime_probe_env", return_value=({}, "server_proc")),
            ):
                return t3v.check_traces(runtime, applied_patches=set())

        # Positive control: recent valid checkedAt (+40s <= now+5s) recovers cleanly (PASS with cold-start note).
        res_valid_oc = _run_oc_tr((started_at + timedelta(seconds=40)).isoformat().replace("+00:00", "Z"))
        self.assertEqual(res_valid_oc.status, "PASS", f"Expected PASS, got {res_valid_oc}")
        self.assertIn("cold-start note", res_valid_oc.summary.lower())
        # Future checkedAt (2099-01-01T00:00:00Z) MUST NOT suppress caught usage timeout (WARN).
        res_future_oc = _run_oc_tr("2099-01-01T00:00:00Z")
        self.assertEqual(res_future_oc.status, "WARN", f"Future opencode cache must not suppress: {res_future_oc}")
        self.assertTrue(any("OpenCode2Client.usageLimits" in d for d in res_future_oc.details))

        # 2. #56 + DS-6: _is_valid_usage_window bounds/kind + resetsAt/nextExpiresAt IsoDateTime=Schema.String vs checkedAt strict ISO.
        self.assertTrue(t3v._is_valid_usage_window({**valid_win, "usedPercent": 0}))
        self.assertTrue(t3v._is_valid_usage_window({**valid_win, "usedPercent": 100}))
        self.assertFalse(t3v._is_valid_usage_window({**valid_win, "usedPercent": -0.1}))
        self.assertFalse(t3v._is_valid_usage_window({**valid_win, "usedPercent": 100.1}))
        self.assertFalse(t3v._is_valid_usage_window({**valid_win, "kind": "daily"}))
        # DS-6: resetsAt and nextExpiresAt accept arbitrary strings (IsoDateTime=Schema.String), reject non-strings.
        self.assertTrue(t3v._is_valid_usage_window({**valid_win, "resetsAt": "not-an-iso-string"}))
        self.assertFalse(t3v._is_valid_usage_window({**valid_win, "resetsAt": 123}))
        self.assertFalse(t3v._is_valid_usage_window({**valid_win, "resetsAt": None}))
        k_rc_ok, _, _ = t3v._parse_validated_usage_limits({
            "usageLimits": {
                "checkedAt": "2026-12-22T09:00:10Z",
                "windows": [valid_win],
                "resetCredits": {"availableCount": 1, "nextExpiresAt": "soon"},
            }
        })
        self.assertEqual(k_rc_ok, "ok")
        for bad_exp in (None, 123, {}):
            k_rc_bad, _, _ = t3v._parse_validated_usage_limits({
                "usageLimits": {
                    "checkedAt": "2026-12-22T09:00:10Z",
                    "windows": [valid_win],
                    "resetCredits": {"availableCount": 1, "nextExpiresAt": bad_exp},
                }
            })
            self.assertEqual(k_rc_bad, "malformed")
        # checkedAt stays strictly ISO.
        k_bad_ts, _, _ = t3v._parse_validated_usage_limits({
            "usageLimits": {"checkedAt": "not-iso", "windows": [valid_win]}
        })
        self.assertEqual(k_bad_ts, "malformed")

        # 3. #56: all_providers_ready_since rejects future usageLimits.checkedAt (> now + 5s) even when top-level checkedAt is valid!
        for p in t3v.CORE_PROVIDERS:
            d: dict[str, Any] = {
                "instanceId": p,
                "driver": p,
                "enabled": True,
                "installed": True,
                "models": [],
                "version": "1.0.0",
                "status": "ready",
                "auth": {"status": "authenticated"},
                "checkedAt": (started_at + timedelta(seconds=10)).isoformat().replace("+00:00", "Z"),
            }
            if p in t3v.QUOTA_PROVIDERS:
                d["usageLimits"] = {
                    "checkedAt": (
                        (now_utc + timedelta(seconds=6)).isoformat().replace("+00:00", "Z")
                        if p == "opencode"
                        else (started_at + timedelta(seconds=10)).isoformat().replace("+00:00", "Z")
                    ),
                    "windows": [valid_win],
                }
            (self.caches / f"{p}.json").write_text(json.dumps(d), encoding="utf-8")
        with mock.patch.object(t3v, "CACHES", self.caches), mock.patch.object(t3v, "datetime", _FrozenDT):
            self.assertFalse(t3v.all_providers_ready_since(started_at))

    def test_round55_ds1_sqlite_tab_whitespace_project_id(self) -> None:
        # DS-1 + W2-1 #4/#6: skip soft-deleted rows & tab/newline whitespace rows, select "p-valid",
        # and pass --base-dir str(T3_HOME) to both t3 thread list and t3 thread start!
        db_file = self.userdata / "statev2.sqlite"
        con = t3v.sqlite3.connect(str(db_file))
        try:
            con.execute("CREATE TABLE projection_projects (project_id ANY, title TEXT, deleted_at TEXT)")
            con.execute(
                "INSERT INTO projection_projects VALUES "
                "('p-deleted', 'gone', '2026-12-20T00:00:00Z'), "
                "('\t', 'tab', NULL), "
                "('\n ', 'nl', NULL), "
                "('p-valid', 'good', NULL)"
            )
            con.commit()
        finally:
            con.close()

        rpc_cmds: list[list[str]] = []

        def _fake_cmd(cmd: list[str], timeout: float = 20.0) -> tuple[int, str, str]:
            rpc_cmds.append(cmd)
            if "doctor" in cmd:
                return (0, "OK", "")
            if "thread" in cmd and "list" in cmd:
                return (0, "[]", "")
            if "thread" in cmd and "start" in cmd:
                return (0, json.dumps({"status": "completed", "reply": "`T3_AG_OK`"}), "")
            return (0, "", "")

        with (
            mock.patch.object(t3v, "HOME", self.fake_home),
            mock.patch.object(t3v, "T3_HOME", self.t3_home),
            mock.patch.object(t3v, "USERDATA", self.userdata),
            mock.patch.object(t3v, "OPENCODE_DB", self.root / "missing-oc.db"),
            mock.patch.object(t3v, "run_cmd", side_effect=_fake_cmd),
        ):
            res_db = t3v.check_database(server_alive=True)
        self.assertEqual(res_db.status, "PASS", f"Expected PASS, got {res_db}")
        tl_cmds = [c for c in rpc_cmds if "thread" in c and "list" in c]
        self.assertEqual(len(tl_cmds), 1)
        self.assertIn("--base-dir", tl_cmds[0])
        self.assertIn(str(self.t3_home), tl_cmds[0])
        self.assertIn("--project=p-valid", tl_cmds[0])

        # Non-vacuous run_live_probes test: populate 1 provider cache, mock run_cmd, assert --base-dir & p-valid!
        (self.caches / "antigravity.json").write_text(
            json.dumps({
                "instanceId": "antigravity",
                "driver": "antigravity",
                "enabled": True,
                "installed": True,
                "version": "1.6.2",
                "models": [{"slug": "gemini-helium"}],
            }),
            encoding="utf-8",
        )
        with (
            mock.patch.object(t3v, "HOME", self.fake_home),
            mock.patch.object(t3v, "T3_HOME", self.t3_home),
            mock.patch.object(t3v, "USERDATA", self.userdata),
            mock.patch.object(t3v, "CACHES", self.caches),
            mock.patch.object(t3v, "run_cmd", side_effect=_fake_cmd),
        ):
            res_lp = t3v.run_live_probes()
        self.assertEqual(res_lp.status, "WARN", f"Expected 1/5 WARN (4 skipped), got {res_lp}")
        ts_cmds = [c for c in rpc_cmds if "thread" in c and "start" in c]
        self.assertEqual(len(ts_cmds), 1)
        self.assertIn("--base-dir", ts_cmds[0])
        self.assertIn(str(self.t3_home), ts_cmds[0])
        self.assertIn("p-valid", ts_cmds[0])

    def test_round55_ds2_runtime_trace_report_notify_redaction(self) -> None:
        # DS-2 (+ bonus exit._tag): dict/list canaries MUST NEVER leak raw secret text anywhere!
        bad_rt: dict[str, Any] = {
            "pid": {"secret": "SEC_PID"},
            "serverVersion": {"secret": "SEC_VER"},
            "startedAt": {"secret": "SEC_START"},
            "origin": {"secret": "SEC_ORIGIN"},
            "host": {"secret": "SEC_HOST"},
            "port": {"secret": "SEC_PORT"},
        }
        # 1. check_server stopped + live (bad origin AND bad host/port) -> zero leakage, urlopen never called on bad origin.
        res_srv_stop = t3v.check_server(bad_rt, "0.1.18")
        self.assertNotIn("SEC_", res_srv_stop.summary + "\n" + "\n".join(res_srv_stop.details))
        self.assertIn("<dict>", res_srv_stop.summary)

        for live_rt in (
            bad_rt,
            {"pid": 123, "serverVersion": ["SEC_VER_L"], "startedAt": {"k": "SEC_ST"}, "host": {"k": "SEC_H"}, "port": ["SEC_P"]},
        ):
            with (
                mock.patch.object(t3v, "is_server_running", return_value=True),
                mock.patch.object(t3v.urllib.request, "urlopen", side_effect=AssertionError("must not open bad origin")),
            ):
                res_srv_live = t3v.check_server(live_rt, "0.1.18")
            self.assertEqual(res_srv_live.status, "FAIL")
            joined = res_srv_live.summary + "\n" + "\n".join(res_srv_live.details)
            self.assertNotIn("SEC_", joined, f"Leaked in check_server: {joined}")

        # 2. check_traces stopped + live (dict/list name, desktop event message/name, exit.cause, exit._tag).
        res_tr_stop = t3v.check_traces(bad_rt, server_alive=False)
        self.assertNotIn("SEC_", res_tr_stop.summary)
        self.assertIn("<dict>", res_tr_stop.summary)

        started_at = datetime(2026, 12, 22, 9, 0, 0, tzinfo=timezone.utc)
        cutoff_ns = int(started_at.timestamp() * 1_000_000_000)
        logs_dir = self.userdata / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        (logs_dir / "server.trace.ndjson").write_text(
            json.dumps({
                "type": "effect-span",
                "name": {"k": "SEC_SPAN_NAME"},
                "traceId": "t1",
                "spanId": "s1",
                "startTimeUnixNano": str(cutoff_ns + 1_000_000),
                "endTimeUnixNano": str(cutoff_ns + 2_000_000),
                "exit": {"_tag": {"k": "SEC_EXIT_TAG"}, "cause": {"k": "SEC_EXIT_CAUSE"}},
            }) + "\n",
            encoding="utf-8",
        )
        (logs_dir / "desktop.trace.ndjson").write_text(
            json.dumps({
                "type": "effect-span",
                "name": ["SEC_DESK_NAME"],
                "traceId": "t2",
                "spanId": "s2",
                "startTimeUnixNano": str(cutoff_ns + 1_000_000),
                "endTimeUnixNano": str(cutoff_ns + 2_000_000),
                "exit": {"_tag": "Success"},
                "events": [{"name": "ev", "attributes": {"effect.logLevel": "WARN", "message": {"k": "SEC_EV_MSG"}}}],
            }) + "\n",
            encoding="utf-8",
        )
        with (
            mock.patch.object(t3v, "HOME", self.fake_home),
            mock.patch.object(t3v, "T3_HOME", self.t3_home),
            mock.patch.object(t3v, "USERDATA", self.userdata),
            mock.patch.object(t3v, "LOGS", logs_dir),
            mock.patch.object(t3v, "CACHES", self.caches),
            mock.patch.object(t3v, "read_runtime_probe_env", return_value=({}, "server_proc")),
        ):
            res_tr_live = t3v.check_traces({"pid": 123, "startedAt": started_at.isoformat().replace("+00:00", "Z")})
        joined_tr = res_tr_live.summary + "\n" + "\n".join(res_tr_live.details)
        self.assertEqual(res_tr_live.status, "WARN")
        self.assertNotIn("SEC_", joined_tr, f"Leaked in check_traces: {joined_tr}")
        self.assertIn("<dict>", joined_tr)
        self.assertIn("<list>", joined_tr)

        # 3. format_report + send_notification + main() with dict serverVersion / startedAt.
        rep_txt = t3v.format_report([t3v.CheckResult("server", "PASS", "ok")], "PASS", "pkg", "1.0", {"k": "SEC_REP_VER"}, False)
        self.assertNotIn("SEC_REP_VER", rep_txt)
        self.assertIn("<dict>", rep_txt)

        sent: list[tuple[str, str, str]] = []
        with (
            mock.patch.object(t3v.shutil, "which", return_value="/usr/bin/notify-send"),
            mock.patch.object(
                t3v,
                "_send_desktop_notification",
                side_effect=lambda u, t, b, **kw: sent.append((u, t, b)) or True,
            ),
        ):
            t3v.send_notification("FAIL", {"k": "SEC_NOTIF_VER"}, [t3v.CheckResult("server", "FAIL", "bad")])
        self.assertEqual(len(sent), 1)
        self.assertNotIn("SEC_NOTIF_VER", sent[0][1])
        self.assertIn("<dict>", sent[0][1])

        out_buf = io.StringIO()
        patches = [
            mock.patch.object(sys, "argv", ["t3-verify", "--no-state", "--json"]),
            mock.patch.object(sys, "stdout", out_buf),
            mock.patch.object(t3v, "get_installed_packages", return_value={"t3code-nightly-bin": "0.1.18_nightly.20261222.6614-1"}),
            mock.patch.object(t3v, "get_server_runtime", return_value=bad_rt),
            mock.patch.object(t3v, "is_server_running", return_value=False),
            mock.patch.object(t3v, "fetch_patches_status", return_value=(0, {"patches": []}, "")),
            mock.patch.object(t3v, "check_package", return_value=(t3v.CheckResult("package", "PASS", "ok"), "t3code-nightly-bin", "0.1.18-nightly.20261222.6614")),
            mock.patch.object(t3v, "check_cli", return_value=t3v.CheckResult("cli", "PASS", "ok")),
            mock.patch.object(t3v, "check_database", return_value=t3v.CheckResult("database", "PASS", "ok")),
            mock.patch.object(t3v, "check_settings", return_value=t3v.CheckResult("settings", "PASS", "ok")),
            mock.patch.object(t3v, "check_providers", return_value=t3v.CheckResult("providers", "PASS", "ok")),
            mock.patch.object(t3v, "check_integrations", return_value=t3v.CheckResult("integrations", "PASS", "ok")),
            mock.patch.object(t3v, "check_skills", return_value=t3v.CheckResult("skills", "PASS", "ok")),
            mock.patch.object(t3v, "check_patches", return_value=t3v.CheckResult("patches", "PASS", "ok")),
        ]
        with contextlib.ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            t3v.main()
        self.assertNotIn("SEC_", out_buf.getvalue())

    def test_round55_ds3_all_16_nested_dict_validators_and_ds5_unicode17(self) -> None:
        # DS-5: Unicode 17.0 casefold parity with Node v26 .toLocaleLowerCase()
        self.assertFalse(t3v._is_valid_speech_custom_words([{"term": "\ua7ce", "aliases": ["\ua7cf"]}]))
        self.assertFalse(t3v._is_valid_speech_custom_words([{"term": "\U00016ea0", "aliases": ["\U00016ebb"]}]))
        self.assertTrue(t3v._is_valid_speech_custom_words([{"term": "\ua7ce", "aliases": ["\ua7d3"]}]))

        # DS-3: All 16 strict/nullable dict fields — rich valid payload passes, each invalid case fails!
        rich_valid: dict[str, Any] = {
            "storageCleanup": {
                "worktreeKeepWhen": "tracked-changes",
                "worktreeAfterDays": 30,
                "worktreeSettledAfterDays": 0,
                "worktreeOnMerge": True,
                "worktreeOnDelete": False,
                "worktreeUnchanged": True,
                "browserArtifactsAfterDays": None,
                "logsAfterDays": 3650,
            },
            "offeredSourceControlProviders": {"github": True, "gitlab": False},
            "defaultSidebarRowLayout": {"main": ["a", "b"], "empty": []},
            "projectAgentBrowserAccessOverrides": {"proj1": True},
            "projectAutoPullOverrides": {"proj1": False},
            "projectScriptOverrides": {
                "proj1": None,
                "proj2": [{"id": "s1", "name": "Test", "command": "npm test", "icon": "test", "runOnWorktreeCreate": False}],
            },
            "sourceControlHosts": {"github.com": {"custom": 1}},
            "usageModelAliases": {"sonnet": "claude-sonnet-4-6"},
            "usagePriceOverrides": {
                "m1": {"inputCostPerMillionTokens": 0, "outputCostPerMillionTokens": 1.5, "cacheReadCostPerMillionTokens": 0.1}
            },
            "secretProviders": {"op1": {"kind": "1password", "label": "My 1P", "config": {"vault": 1}}},
            "textGenerators": {
                "local-llm": {"kind": "openaiCompatible", "baseUrl": "http://127.0.0.1:8080/v1", "label": "Local", "apiKey": "", "enabled": True},
                "anth": {"kind": "anthropic", "baseUrl": "https://api.example.com/v1", "apiKey": {"provider": "keychain", "reference": "anth/key"}},
            },
            "backgroundActivity": {
                "schemaVersion": 1,
                "profile": "custom",
                "baseProfile": "balanced",
                "overrides": {"automaticGitFetchInterval": 60000, "pauseWhenOnBattery": True},
            },
            "mcpServers": {
                "my_srv": {"enabled": True, "transport": {"type": "stdio", "command": "npx", "args": ["-y", "foo"], "env": [{"name": "A", "value": "1", "sensitive": True}]}},
                "my-http": {"transport": {"type": "http", "url": "https://mcp.example.com", "headers": [{"name": "Auth", "value": ""}], "oauth": {"clientId": "cid", "clientSecret": {"value": "s", "sensitive": True, "storedAs": {"server": "old"}}}}},
                "snip-stdio": {"command": "uvx", "args": ["tool"], "env": {"TOKEN": "abc"}, "disabled": True},
                "snip-list-env": {"command": "uvx", "env": [{"name": "A", "value": "1"}]},
                "snip-http": {"serverUrl": "https://mcp.example.com", "headers": {"Authorization": "Bearer x"}, "oauth": {"clientId": "cid", "clientSecret": "rawsec"}},
            },
            "projectSettingsOverrides": {
                "proj1": {
                    "unknownFutureKey": {"anything": 1},
                    "worktreeSubmodules": "invalid-ignored-fc",
                    "mcpServers": "invalid-ignored-fc",
                    "disabledSkills": 123,
                    "defaultAutoPull": True,
                    "defaultThreadEnvMode": "worktree",
                    "responseStreamingMode": "token",
                    "sidebarAutoSettleAfterDays": 14,
                    "worktreeCleanup": {"mode": "off"},
                    "providerInstances": {"codex": {"enabled": False}},
                }
            },
            "providerModelPreferences": {"codex": {"hiddenModels": ["m1"], "modelOrder": ["m2"]}},
            "worktreeCleanup": {
                "mode": "custom",
                "rules": {"worktreeAfterDays": 7, "worktreeOnMerge": True, "worktreeOnDelete": False, "worktreeUnchanged": False},
            },
        }
        self.assertEqual(t3v._validate_known_server_settings_siblings(rich_valid), [])
        self.assertEqual(
            t3v._validate_known_server_settings_siblings({"providerModelPreferences": None, "worktreeCleanup": None}),
            [],
        )

        invalid_cases: list[tuple[str, dict[str, Any]]] = [
            ("storageCleanup", {"storageCleanup": {"worktreeOnMerge": "yes"}}),
            ("storageCleanup", {"storageCleanup": {"worktreeAfterDays": 0}}),
            ("storageCleanup", {"storageCleanup": {"worktreeKeepWhen": "bogus"}}),
            ("offeredSourceControlProviders", {"offeredSourceControlProviders": {"github": "yes"}}),
            ("defaultSidebarRowLayout", {"defaultSidebarRowLayout": {"main": "not-list"}}),
            ("defaultSidebarRowLayout", {"defaultSidebarRowLayout": {"main": [123]}}),
            ("projectAgentBrowserAccessOverrides", {"projectAgentBrowserAccessOverrides": {"p1": "true"}}),
            ("projectAgentBrowserAccessOverrides", {"projectAgentBrowserAccessOverrides": {"  ": True}}),
            ("projectAutoPullOverrides", {"projectAutoPullOverrides": {"p1": 1}}),
            ("projectScriptOverrides", {"projectScriptOverrides": {"p1": [{}]}}),
            ("sourceControlHosts", {"sourceControlHosts": {"github.com": "nope"}}),
            ("usageModelAliases", {"usageModelAliases": {"a": "   "}}),
            ("usagePriceOverrides", {"usagePriceOverrides": {"m1": {"inputCostPerMillionTokens": -1, "outputCostPerMillionTokens": 1}}}),
            ("secretProviders", {"secretProviders": {"bad slug!": {"kind": "op", "label": "L"}}}),
            ("textGenerators", {"textGenerators": {"g1": {"kind": "anthropic", "baseUrl": "https://user:pass@api.example.com"}}}),
            ("textGenerators", {"textGenerators": {"g1": {"kind": "anthropic", "baseUrl": "https://api.example.com?k=v"}}}),
            ("textGenerators", {"textGenerators": {"g1": {"kind": "anthropic", "baseUrl": "https://bad host.com"}}}),
            ("backgroundActivity", {"backgroundActivity": {"schemaVersion": 2}}),
            ("backgroundActivity", {"backgroundActivity": {"overrides": {"automaticGitFetchInterval": "30s"}}}),
            ("mcpServers", {"mcpServers": {"foo": {}}}),
            ("mcpServers", {"mcpServers": {"t3-code": {"command": "npx"}}}),
            ("mcpServers", {"mcpServers": {"snip1": {"command": "uvx", "env": {"A": 123}}}}),
            ("mcpServers", {"mcpServers": {"snip1": {"command": "uvx", "env": [{"bad": "1"}]}}}),
            ("mcpServers", {"mcpServers": {"h1": {"transport": {"type": "http", "url": "https://x", "oauth": {"clientId": "c", "clientSecret": "raw"}}}}}),
            ("projectSettingsOverrides", {"projectSettingsOverrides": {"proj1": {"defaultAutoPull": "yes"}}}),
            ("projectSettingsOverrides", {"projectSettingsOverrides": {"proj1": {"providerInstances": {"codex": {"enabled": "no"}}}}}),
            ("providerModelPreferences", {"providerModelPreferences": {"codex": {"hiddenModels": [123]}}}),
            ("worktreeCleanup", {"worktreeCleanup": {"mode": "custom"}}),
            ("worktreeCleanup", {"worktreeCleanup": {"mode": "custom", "rules": {"worktreeAfterDays": 7}}}),
        ]
        for expected_field, payload in invalid_cases:
            errs = t3v._validate_known_server_settings_siblings(payload)
            self.assertIn(expected_field, errs, f"Expected {expected_field} failure for {payload!r}, got {errs}")


class TestRound6Hardening(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.fake_home = self.root / "home"
        self.t3_home = self.fake_home / ".t3"
        self.userdata = self.t3_home / "userdata"
        self.caches = self.t3_home / "caches"
        self.logs = self.userdata / "logs"
        for d in (self.userdata, self.caches, self.logs, self.fake_home / ".local/bin"):
            d.mkdir(parents=True, exist_ok=True)
        t3v._DOCTOR_RUN_CACHE.clear()

    def tearDown(self) -> None:
        t3v._DOCTOR_RUN_CACHE.clear()
        self._tmp.cleanup()

    def test_doctor_cache_transient_noncache_clear_after_wait_and_accepted_honored(self) -> None:
        t3_bin = self.fake_home / ".local/bin/t3"
        t3_bin.write_text("#!/bin/sh\n", encoding="utf-8")
        os.chmod(t3_bin, 0o755)
        settings_path = self.userdata / "settings.json"
        # Future unknown sibling enum value accepted by upstream doctor, plus valid providerInstances overlay.
        settings_path.write_text(
            json.dumps({
                "branchNamingMode": "future_mode_v9",
                "providerInstances": {
                    "opencode": {
                        "driver": "opencode",
                        "environment": [{"name": "T3CODE_OPENCODE_PROBE_TIMEOUT_MS", "value": "60000"}],
                    }
                },
            }),
            encoding="utf-8",
        )

        # 1. Transient non-zero doctor error (no rejection text) MUST NOT be cached; next call re-runs doctor!
        responses = iter([
            (1, "", "Error: SQLITE_BUSY database is locked"),
            (0, "Doctor clean", ""),
        ])
        calls = {"n": 0}

        def _fake_doc(cmd: list[str], timeout: float = 20.0) -> tuple[int, str, str]:
            calls["n"] += 1
            return next(responses)

        with (
            mock.patch.object(t3v, "HOME", self.fake_home),
            mock.patch.object(t3v, "T3_HOME", self.t3_home),
            mock.patch.object(t3v, "USERDATA", self.userdata),
            mock.patch.object(t3v, "run_cmd", side_effect=_fake_doc),
        ):
            v1, _ = t3v._get_doctor_settings_verdict()
            self.assertEqual(v1, "unknown")
            # Second call MUST re-run doctor (not reuse transient rc=1) -> now accepted!
            v2, _ = t3v._get_doctor_settings_verdict()
            self.assertEqual(v2, "accepted")
            self.assertEqual(calls["n"], 2)
            # Honoring doctor "accepted": check_settings PASSES and providerInstances overlay is readable!
            res_set = t3v.check_settings()
            self.assertEqual(res_set.status, "PASS", f"Expected PASS when doctor accepted, got {res_set}")
            sv, insts = t3v._read_validated_provider_instances()
            self.assertTrue(sv)
            self.assertIn("opencode", insts)
            self.assertEqual(calls["n"], 2)  # still cached from the rc=0 run!

        # 2. Even when doctor returns "accepted", legacy usageLimitSources.antigravity MUST STILL FAIL!
        settings_path.write_text(
            json.dumps({"branchNamingMode": "future_mode_v9", "usageLimitSources": {"antigravity": {"kind": "http", "url": "http://127.0.0.1:1"}}}),
            encoding="utf-8",
        )
        with (
            mock.patch.object(t3v, "HOME", self.fake_home),
            mock.patch.object(t3v, "T3_HOME", self.t3_home),
            mock.patch.object(t3v, "USERDATA", self.userdata),
            mock.patch.object(t3v, "run_cmd", return_value=(0, "Doctor clean", "")),
        ):
            res_ag = t3v.check_settings()
        self.assertEqual(res_ag.status, "FAIL")
        self.assertIn("Legacy usageLimitSources.antigravity", res_ag.summary)

        # 3. _DOCTOR_RUN_CACHE is cleared immediately after maybe_wait_for_startup in main().
        t3v._DOCTOR_RUN_CACHE[("k", "k", "k", None, None, 1)] = (None, (0, None, []))
        rt_ok = {"pid": 1, "startedAt": "2026-12-22T09:00:00Z", "serverVersion": "0.1.18-nightly.20261222.6614"}
        out_buf = io.StringIO()
        patches = [
            mock.patch.object(sys, "argv", ["t3-verify", "--no-state", "--wait-startup", "1"]),
            mock.patch.object(sys, "stdout", out_buf),
            mock.patch.object(t3v, "get_installed_packages", return_value={"t3code-nightly-bin": "0.1.18_nightly.20261222.6614-2"}),
            mock.patch.object(t3v, "get_server_runtime", return_value=rt_ok),
            mock.patch.object(t3v, "is_server_running", return_value=True),
            mock.patch.object(t3v, "is_server_predating_package", return_value=False),
            mock.patch.object(t3v, "maybe_wait_for_startup", return_value=rt_ok),
            mock.patch.object(t3v, "fetch_patches_status", return_value=(0, {"patches": []}, "")),
            mock.patch.object(t3v, "check_package", return_value=(t3v.CheckResult("package", "PASS", "ok"), "t3code-nightly-bin", "0.1.18-nightly.20261222.6614")),
            mock.patch.object(t3v, "check_cli", return_value=t3v.CheckResult("cli", "PASS", "ok")),
            mock.patch.object(t3v, "check_server", return_value=t3v.CheckResult("server", "PASS", "ok")),
            mock.patch.object(t3v, "check_database", return_value=t3v.CheckResult("database", "PASS", "ok")),
            mock.patch.object(t3v, "check_settings", return_value=t3v.CheckResult("settings", "PASS", "ok")),
            mock.patch.object(t3v, "check_providers", return_value=t3v.CheckResult("providers", "PASS", "ok")),
            mock.patch.object(t3v, "check_traces", return_value=t3v.CheckResult("traces", "PASS", "ok")),
            mock.patch.object(t3v, "check_integrations", return_value=t3v.CheckResult("integrations", "PASS", "ok")),
            mock.patch.object(t3v, "check_skills", return_value=t3v.CheckResult("skills", "PASS", "ok")),
            mock.patch.object(t3v, "check_patches", return_value=t3v.CheckResult("patches", "PASS", "ok")),
        ]
        with contextlib.ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            rc = t3v.main()
        self.assertEqual(rc, 0)
        self.assertEqual(len(t3v._DOCTOR_RUN_CACHE), 0)

    def test_unhashable_list_dict_in_all_9_enum_sites_device_hosts_and_whatwg_urls(self) -> None:
        # 1. Unhashable list/dict in ALL 9 frozenset sites MUST NEVER raise TypeError!
        for bad_val in (["x"], {"k": "v"}):
            for field, payload in (
                ("snoozePresets", {"snoozePresets": [{"kind": "at", "day": bad_val, "time": "09:00"}]}),
                ("defaultProjectScripts", {"defaultProjectScripts": [{"id": "s1", "name": "T", "command": "x", "icon": bad_val, "runOnWorktreeCreate": False}]}),
                ("storageCleanup", {"storageCleanup": {"worktreeKeepWhen": bad_val}}),
                ("worktreeCleanup", {"worktreeCleanup": {"mode": "custom", "rules": {"worktreeAfterDays": 7, "worktreeOnMerge": False, "worktreeOnDelete": False, "worktreeUnchanged": False, "worktreeKeepWhen": bad_val}}}),
                ("backgroundActivity", {"backgroundActivity": {"profile": bad_val}}),
                ("backgroundActivity", {"backgroundActivity": {"baseProfile": bad_val}}),
                ("projectSettingsOverrides", {"projectSettingsOverrides": {"p1": {"defaultRuntimeMode": bad_val}}}),
                ("projectSettingsOverrides", {"projectSettingsOverrides": {"p1": {"branchNamingMode": bad_val}}}),
            ):
                errs = t3v._validate_known_server_settings_siblings(payload)
                self.assertIn(field, errs, f"Expected clean error (no TypeError) for {field}={bad_val!r}")
            self.assertFalse(
                t3v._is_valid_usage_window({"id": "w1", "kind": bad_val, "label": "S", "usedPercent": 10})
            )

        # 2. _SNOOZE_TIME_RE rejects non-ASCII Arabic-Indic digits.
        for bad_tm in ("1\u0662:0\u0665", "23:5\u0669"):
            self.assertIn(
                "snoozePresets",
                t3v._validate_known_server_settings_siblings({"snoozePresets": [{"kind": "at", "day": "today", "time": bad_tm}]}),
            )

        # 3. deviceHosts / easDeviceHosts / simlockDeviceHosts positive + negative + uniqueness + cross-field rules.
        self.assertEqual(
            t3v._validate_known_server_settings_siblings({
                "deviceHosts": [{"id": "mac1", "label": "Mac", "target": "user@host", "port": 2222}],
                "easDeviceHosts": [{"kind": "eas", "id": "expo1", "label": "Expo", "maxSessionMinutes": 60, "idleMinutes": 15}],
                "simlockDeviceHosts": [{"kind": "simlock", "id": "sim1", "label": "Sim", "gatewayUrl": "https://gw.example:4700/", "maxLeases": 3, "maxLeaseMinutes": 60}],
            }),
            [],
        )
        for exp_f, bad_dh in (
            ("deviceHosts", {"deviceHosts": [{"id": "local", "label": "L", "target": "host"}]}),
            ("deviceHosts", {"deviceHosts": [{"id": "h1", "label": "A", "target": "a"}, {"id": " h1 ", "label": "B", "target": "b"}]}),
            ("deviceHosts", {"deviceHosts": [{"id": "h1", "label": "A", "target": "-oBad"}]}),
            ("deviceHosts", {"deviceHosts": [{"id": "h1", "label": "A", "target": "a\u00a0b"}]}),
            ("easDeviceHosts", {"easDeviceHosts": [{"id": "e1", "label": "E"}]}),
            ("easDeviceHosts", {"easDeviceHosts": [{"kind": "eas", "id": "e1", "label": "E", "idleMinutes": 30}]}),
            ("easDeviceHosts", {"easDeviceHosts": [{"kind": "eas", "id": "e1", "label": "E", "maxSessionMinutes": 10}]}),
            ("simlockDeviceHosts", {"simlockDeviceHosts": [{"kind": "simlock", "id": "s1", "label": "S", "gatewayUrl": "https://gw/api"}]}),
            ("simlockDeviceHosts", {"simlockDeviceHosts": [{"kind": "simlock", "id": "s1", "label": "S", "gatewayUrl": "https://gw", "maxLeaseMinutes": 4}]}),
        ):
            self.assertIn(exp_f, t3v._validate_known_server_settings_siblings(bad_dh), f"Bad {bad_dh!r}")

        # 4. WHATWG textGenerators.baseUrl rules.
        for ok_url in (
            "http://[::1]:8080/v1",
            "http://[::ffff:192.0.2.128]/v1",
            "http://0177.0.0.1/v1",
            "http://0x7f.1/v1",
            "http://1.2.3.4./v1",
            "http:\\\\example.com\\v1",
        ):
            self.assertTrue(t3v._is_valid_text_generator_base_url(ok_url), f"Should accept {ok_url!r}")
        for bad_url in (
            "http://192.168.1.300:8080/v1",
            "http://192.168.1.1.1/v1",
            "http://08.0.0.1/v1",
            "http://foo.123/v1",
            "http://a|b",
            "http://example.com%20/v1",
            "http://[2001:db8:::1]/v1",
            "http://[::1%25lo]:8080/v1",
        ):
            self.assertFalse(t3v._is_valid_text_generator_base_url(bad_url), f"Should reject {bad_url!r}")

    def test_providers_identity_probe_failed_live_windows_stopped_malformed_and_ready_since(self) -> None:
        started_at = datetime(2026, 12, 22, 9, 0, 0, tzinfo=timezone.utc)
        now_utc = started_at + timedelta(seconds=150.0)
        valid_win = {"id": "five_hour", "kind": "session", "label": "Session", "usedPercent": 25}
        rt = {"pid": 123, "startedAt": started_at.isoformat().replace("+00:00", "Z"), "serverVersion": "0.1.18"}

        class _FrozenDT(datetime):
            @classmethod
            def now(cls, tz: Any = None) -> datetime:
                return now_utc if tz is not None else now_utc.replace(tzinfo=None)

        def _iso(off: float) -> str:
            return (started_at + timedelta(seconds=off)).isoformat().replace("+00:00", "Z")

        def _write_all(overrides: dict[str, dict[str, Any]] | None = None) -> None:
            for p in t3v.CORE_PROVIDERS:
                d: dict[str, Any] = {
                    "instanceId": p,
                    "driver": p,
                    "enabled": True,
                    "installed": True,
                    "models": [],
                    "status": "ready",
                    "auth": {"status": "authenticated"},
                    "version": "1.0.0",
                    "checkedAt": _iso(15.0),
                }
                if p in t3v.QUOTA_PROVIDERS:
                    d["usageLimits"] = {"checkedAt": _iso(15.0), "windows": [valid_win]}
                if overrides and p in overrides:
                    d.update(overrides[p])
                (self.caches / f"{p}.json").write_text(json.dumps(d), encoding="utf-8")

        # 1. Cache identity mismatches (instanceId, driver, enabled=False, installed=False) FAIL check_providers & ready_since.
        for bad_override in (
            {"instanceId": "WRONG"},
            {"driver": "WRONG"},
            {"enabled": False},
            {"installed": False},
        ):
            _write_all({"codex": bad_override})
            with (
                mock.patch.object(t3v, "HOME", self.fake_home),
                mock.patch.object(t3v, "T3_HOME", self.t3_home),
                mock.patch.object(t3v, "USERDATA", self.userdata),
                mock.patch.object(t3v, "CACHES", self.caches),
                mock.patch.object(t3v, "datetime", _FrozenDT),
                mock.patch.object(t3v, "read_runtime_probe_env", return_value=({}, "server_proc")),
            ):
                res_id = t3v.check_providers(rt, server_alive=True, applied_patches=set())
                self.assertEqual(res_id.status, "FAIL", f"Expected FAIL for {bad_override!r}, got {res_id}")
                self.assertFalse(t3v.all_providers_ready_since(started_at))

        # 2. probeFailed + valid live windows at +120s (past 40s cold_usage_window_s, within 360s grace) -> WARN (not FAIL!)
        #    in BOTH ready branch AND Codex cold-catalog branch; windows=[] at +120s STILL FAILS!
        _write_all({
            "codex": {
                "usageLimits": {
                    "checkedAt": _iso(120.0),
                    "unavailable": {"reason": "probeFailed", "message": "initial usage probe timed out"},
                    "windows": [valid_win],
                }
            }
        })
        with (
            mock.patch.object(t3v, "HOME", self.fake_home),
            mock.patch.object(t3v, "T3_HOME", self.t3_home),
            mock.patch.object(t3v, "USERDATA", self.userdata),
            mock.patch.object(t3v, "CACHES", self.caches),
            mock.patch.object(t3v, "datetime", _FrozenDT),
            mock.patch.object(t3v, "read_runtime_probe_env", return_value=({}, "server_proc")),
        ):
            res_live_win = t3v.check_providers(rt, server_alive=True, applied_patches=set())
        self.assertEqual(res_live_win.status, "WARN", f"probeFailed + live windows must WARN, got {res_live_win}")

        _write_all({
            "codex": {
                "status": "warning",
                "auth": {"status": "authenticated"},
                "message": "Codex did not return its model catalog in time.",
                "checkedAt": _iso(35.0),
                "usageLimits": {
                    "checkedAt": _iso(120.0),
                    "unavailable": {"reason": "probeFailed", "message": "initial usage probe timed out"},
                    "windows": [valid_win],
                },
            }
        })
        with (
            mock.patch.object(t3v, "HOME", self.fake_home),
            mock.patch.object(t3v, "T3_HOME", self.t3_home),
            mock.patch.object(t3v, "USERDATA", self.userdata),
            mock.patch.object(t3v, "CACHES", self.caches),
            mock.patch.object(t3v, "datetime", _FrozenDT),
            mock.patch.object(t3v, "read_runtime_probe_env", return_value=({}, "server_proc")),
        ):
            res_codex_live_win = t3v.check_providers(rt, server_alive=True, applied_patches=set())
        self.assertEqual(res_codex_live_win.status, "WARN", f"Codex catalog + probeFailed live windows must WARN, got {res_codex_live_win}")

        # Negative control: windows=[] at +120s still FAILS!
        _write_all({
            "codex": {
                "usageLimits": {
                    "checkedAt": _iso(120.0),
                    "unavailable": {"reason": "probeFailed", "message": "late failure"},
                    "windows": [],
                }
            }
        })
        with (
            mock.patch.object(t3v, "HOME", self.fake_home),
            mock.patch.object(t3v, "T3_HOME", self.t3_home),
            mock.patch.object(t3v, "USERDATA", self.userdata),
            mock.patch.object(t3v, "CACHES", self.caches),
            mock.patch.object(t3v, "datetime", _FrozenDT),
            mock.patch.object(t3v, "read_runtime_probe_env", return_value=({}, "server_proc")),
        ):
            self.assertEqual(t3v.check_providers(rt, server_alive=True, applied_patches=set()).status, "FAIL")

        # 3. Stopped non-ready quota provider with malformed usageLimits MUST FAIL (not degrade to WARN).
        _write_all({
            "codex": {
                "status": "error",
                "auth": {"status": "unknown"},
                "message": "err",
                "usageLimits": None,
            }
        })
        with (
            mock.patch.object(t3v, "HOME", self.fake_home),
            mock.patch.object(t3v, "T3_HOME", self.t3_home),
            mock.patch.object(t3v, "USERDATA", self.userdata),
            mock.patch.object(t3v, "CACHES", self.caches),
            mock.patch.object(t3v, "datetime", _FrozenDT),
            mock.patch.object(t3v, "read_runtime_probe_env", return_value=({}, "server_proc")),
        ):
            res_stop_bad = t3v.check_providers(rt, server_alive=False, applied_patches=set())
        self.assertEqual(res_stop_bad.status, "FAIL", f"Stopped non-ready malformed UL must FAIL: {res_stop_bad}")

        # 4. all_providers_ready_since returns False when 1 of 5 core caches is missing, and fails closed on exception.
        _write_all()
        (self.caches / "pi.json").unlink()
        with mock.patch.object(t3v, "CACHES", self.caches), mock.patch.object(t3v, "datetime", _FrozenDT):
            self.assertFalse(t3v.all_providers_ready_since(started_at))
        _write_all()
        with (
            mock.patch.object(t3v, "CACHES", self.caches),
            mock.patch.object(t3v, "datetime", _FrozenDT),
            mock.patch.object(t3v, "_parse_validated_usage_limits", side_effect=RuntimeError("boom")),
        ):
            self.assertFalse(t3v.all_providers_ready_since(started_at))

    def test_traces_auth499_rescan_min_plausible_nul_segments_overflow_oc_correlation_and_coverage_mutants(self) -> None:
        started_at = datetime(2026, 12, 22, 9, 0, 0, tzinfo=timezone.utc)
        now_utc = started_at + timedelta(seconds=120.0)
        cutoff_ns = int(started_at.timestamp() * 1_000_000_000)
        rt = {"pid": 123, "startedAt": started_at.isoformat().replace("+00:00", "Z")}

        class _FrozenDT(datetime):
            @classmethod
            def now(cls, tz: Any = None) -> datetime:
                return now_utc if tz is not None else now_utc.replace(tzinfo=None)

        def _ns(off: float) -> int:
            return cutoff_ns + int(off * 1_000_000_000)

        def _run_tr(
            lines: list[str],
            *,
            desktop_lines: list[str] | None = None,
            applied_patches: set[str] | None = None,
            open_side_effect: Any = None,
        ) -> t3v.CheckResult:
            for p in list(self.logs.glob("*")):
                p.unlink()
            (self.logs / "server.trace.ndjson").write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
            if desktop_lines is not None:
                (self.logs / "desktop.trace.ndjson").write_text("\n".join(desktop_lines) + "\n", encoding="utf-8")
            ctx_list = [
                mock.patch.object(t3v, "HOME", self.fake_home),
                mock.patch.object(t3v, "T3_HOME", self.t3_home),
                mock.patch.object(t3v, "USERDATA", self.userdata),
                mock.patch.object(t3v, "LOGS", self.logs),
                mock.patch.object(t3v, "CACHES", self.caches),
                mock.patch.object(t3v, "datetime", _FrozenDT),
                mock.patch.object(t3v, "read_runtime_probe_env", return_value=({}, "server_proc")),
            ]
            if open_side_effect is not None:
                ctx_list.append(mock.patch.object(t3v, "_open_trace_files_for_session", side_effect=open_side_effect))
            with contextlib.ExitStack() as stack:
                for c in ctx_list:
                    stack.enter_context(c)
                return t3v.check_traces(rt, applied_patches=applied_patches if applied_patches is not None else set())

        # 1. auth499 rescan: vanished files ([]), root spanId collision, recovery spanId collision, and rescan open/read OSError -> WARN!
        auth_root = _make_span(
            "GET",
            tag="Interrupted",
            cause=t3v.WS_SUBSCRIBE_INTERRUPT_MARKER,
            trace_id="auth-t",
            span_id="r1",
            end_ns=_ns(5.2),
            duration_ms=200.0,
            attributes={"http.request.method": "GET", "url.path": "/api/auth/session", "http.response.status_code": 499},
        )
        auth_child = _make_span(
            "environment.auth.session",
            tag="Interrupted",
            cause=t3v.WS_SUBSCRIBE_INTERRUPT_MARKER,
            trace_id="auth-t",
            span_id="c1",
            parent_span_id="r1",
            end_ns=_ns(5.19),
            duration_ms=180.0,
        )
        auth_rec = _make_span(
            "environment.auth.session",
            tag="Success",
            trace_id="auth-t",
            span_id="r2",
            end_ns=_ns(5.4),
            duration_ms=100.0,
        )
        self.assertEqual(_run_tr([auth_root, auth_child, auth_rec]).status, "PASS")

        # 1a. Collision on root spanId (r1) or recovery spanId (r2) -> WARN!
        col_r1 = _make_span("Other.ok", tag="Success", trace_id="auth-t", span_id="r1", end_ns=_ns(6.0), duration_ms=10.0)
        col_r2 = _make_span("Other.ok", tag="Success", trace_id="auth-t", span_id="r2", end_ns=_ns(6.0), duration_ms=10.0)
        self.assertEqual(_run_tr([auth_root, auth_child, auth_rec, col_r1]).status, "WARN")
        self.assertEqual(_run_tr([auth_root, auth_child, auth_rec, col_r2]).status, "WARN")

        # 1b. Rescan yields empty [] (vanished file) or raises OSError on open/read -> WARN!
        orig_open = t3v._open_trace_files_for_session
        for mode in ("empty", "open_err", "read_err"):
            calls = {"n": 0}

            @contextlib.contextmanager
            def _rescan_fault(log_name: str, sa: datetime, m: str = mode) -> Any:
                if log_name == "server.trace.ndjson":
                    calls["n"] += 1
                    if calls["n"] == 2:
                        if m == "empty":
                            yield []
                            return
                        if m == "open_err":
                            raise OSError("EACCES on rescan open")
                        if m == "read_err":
                            class _BoomFH:
                                def __iter__(self) -> Any:
                                    raise OSError("EIO on rescan read")
                            yield [(self.logs / log_name, _BoomFH())]
                            return
                with orig_open(log_name, sa) as files:
                    yield files

            res_f = _run_tr([auth_root, auth_child, auth_rec], open_side_effect=_rescan_fault)
            self.assertEqual(res_f.status, "WARN", f"auth499 rescan {mode} must fail closed: {res_f}")

        # 2. Valid parseable record with endTimeUnixNano="0" MUST NOT clear earlier torn line (oc_dm fails closed).
        oc_parent = _make_span("OpenCodeServerOwner.withServer", trace_id="oc-t", span_id="p1", end_ns=_ns(12.0), duration_ms=2000.0)
        oc_child = _make_span(
            "GET /api/model/default",
            tag="Interrupted",
            cause=t3v.WS_SUBSCRIBE_INTERRUPT_MARKER,
            trace_id="oc-t",
            span_id="c1",
            parent_span_id="p1",
            end_ns=_ns(11.1),
            duration_ms=1000.0,
            attributes={"http.request.method": "GET", "url.path": "/api/model/default"},
        )
        zero_span = _make_span("Zero.ok", trace_id="z-t", span_id="z1", end_ns=0, duration_ms=0.0)
        self.assertEqual(_run_tr(['{"torn_no_ts":', zero_span, oc_parent, oc_child]).status, "WARN")

        # 3. {Failure}\x00\x00{Success} surfaces the complete {Failure} span as WARN + discarded pre-NUL fragment note!
        fail_before_nul = _make_span("Real.crash", tag="Failure", cause="CrashError: lost", trace_id="fn-t", span_id="fn1", end_ns=_ns(20.0))
        ok_after_nul = _make_span("Ok.after", tag="Success", trace_id="fn-t2", span_id="fn2", end_ns=_ns(21.0))
        res_fbn = _run_tr([fail_before_nul + "\x00\x00" + ok_after_nul])
        self.assertEqual(res_fbn.status, "WARN", f"{{Failure}}\\0\\0{{Success}} must surface Failure: {res_fbn}")
        self.assertTrue(any("Real.crash" in d for d in res_fbn.details), f"Got {res_fbn.details}")

        res_disc = _run_tr(["partial_garb\x00\x00" + ok_after_nul])
        self.assertTrue(any("discarded 1 non-empty pre-NUL fragment(s)" in d for d in res_disc.details), f"Got {res_disc.details}")

        # 4. Huge integer durationMs / delayMaxMs / rssMb = 10**400 never raises OverflowError or drops warnings!
        huge_int_str = "1" + ("0" * 400)
        desk_huge = (
            '{"type":"effect-span","name":"desk.op","traceId":"dh1","spanId":"ds1",'
            f'"startTimeUnixNano":"{_ns(10.0)}","endTimeUnixNano":"{_ns(11.0)}","durationMs":{huge_int_str},'
            '"exit":{"_tag":"Success"},"events":[{"name":"w","attributes":{"effect.logLevel":"WARN","message":"huge dur warn"}}]}'
        )
        oc_huge = (
            '{"type":"effect-span","name":"GET","traceId":"oh1","spanId":"os1",'
            f'"startTimeUnixNano":"{_ns(10.0)}","endTimeUnixNano":"{_ns(15.0)}","durationMs":{huge_int_str},'
            '"exit":{"_tag":"Interrupted","cause":"InterruptError: All fibers interrupted without error\\n  at OpenCode2Client.usageLimits"},'
            '"attributes":{"http.request.method":"GET","url.path":"/api/experimental/usage/limits"}}'
        )
        res_huge = _run_tr([oc_huge], desktop_lines=[desk_huge])
        joined_huge = "\n".join(res_huge.details)
        self.assertEqual(res_huge.status, "WARN")
        self.assertIn("desk.op", joined_huge)
        self.assertIn("OpenCode2Client.usageLimits", joined_huge)

        (self.logs / "event-loop-stalls.ndjson").write_text(
            f'{{"time":"{(started_at + timedelta(seconds=70)).isoformat().replace("+00:00", "Z")}","delayMaxMs":{huge_int_str},"rssMb":{huge_int_str}}}\n',
            encoding="utf-8",
        )
        with mock.patch.object(t3v, "LOGS", self.logs):
            st_cnt, _, _, _, st_unc = t3v._check_event_loop_stalls_since(started_at)
        self.assertEqual(st_cnt, 1)
        self.assertGreaterEqual(st_unc, 1)

        # 5. OpenCode correlation + contradictory evidence (#80 #3/#4) + #74 #6 empty-windows mutant killer.
        self.assertFalse(t3v._is_opencode_default_model_timeout_span(
            "GET /api/model/default", t3v.WS_SUBSCRIBE_INTERRUPT_MARKER, {"http.response.status_code": 500}
        ))
        self.assertFalse(t3v._is_opencode_default_model_timeout_span(
            "GET /api/model/default", t3v.WS_SUBSCRIBE_INTERRUPT_MARKER, {"url.full": "http://127.0.0.1:9\u0661/api/model/default"}
        ))
        self.assertFalse(t3v._is_agy_mcp_states_401(
            "POST",
            "HttpClientError: StatusCode error (401 POST http://127.0.0.1:9\u0661/exa.language_server_pb.LanguageServerService/GetMcpServerStates)",
            {
                "http.request.method": "POST",
                "http.response.status_code": 401,
                "server.address": "127.0.0.1",
                "server.port": 91,
                "url.path": "/exa.language_server_pb.LanguageServerService/GetMcpServerStates",
            },
        ))
        # Conflicting parent vs child providerInstanceId MUST fail closed -> WARN!
        oc_parent_other = _make_span(
            "OpenCodeRuntime.loadOpenCode2DirectoryCatalog",
            trace_id="oc-conf",
            span_id="p-conf",
            end_ns=_ns(12.0),
            duration_ms=2000.0,
            attributes={"providerInstanceId": "other"},
        )
        oc_child_def = _make_span(
            "GET /api/model/default",
            tag="Interrupted",
            cause=t3v.WS_SUBSCRIBE_INTERRUPT_MARKER,
            trace_id="oc-conf",
            span_id="c-conf",
            parent_span_id="p-conf",
            end_ns=_ns(11.1),
            duration_ms=1000.0,
            attributes={"providerInstanceId": "opencode"},
        )
        self.assertEqual(_run_tr([oc_parent_other, oc_child_def]).status, "WARN")

        # Custom "lab" OpenCode timeout MUST NOT be suppressed by opencode.json OR unrelated port HTTP-200!
        valid_win = {"id": "five_hour", "kind": "session", "label": "Session", "usedPercent": 10}
        (self.caches / "opencode.json").write_text(
            json.dumps({
                "instanceId": "opencode",
                "driver": "opencode",
                "enabled": True,
                "installed": True,
                "models": [],
                "version": "2.6.6",
                "status": "ready",
                "auth": {"status": "authenticated"},
                "checkedAt": (started_at + timedelta(seconds=40)).isoformat().replace("+00:00", "Z"),
                "usageLimits": {"checkedAt": (started_at + timedelta(seconds=40)).isoformat().replace("+00:00", "Z"), "windows": [valid_win]},
            }),
            encoding="utf-8",
        )
        lab_timeout = _make_span(
            "GET",
            tag="Interrupted",
            cause=f"{t3v.WS_SUBSCRIBE_INTERRUPT_MARKER}\n  at OpenCode2Client.usageLimits",
            trace_id="lab-t",
            span_id="lab-s",
            end_ns=_ns(20.0),
            duration_ms=5000.0,
            attributes={"url.path": "/api/experimental/usage/limits", "providerInstanceId": "lab", "server.address": "127.0.0.1", "server.port": 55555},
        )
        other_port_200 = _make_span(
            "GET",
            tag="Success",
            trace_id="def-t",
            span_id="def-s",
            end_ns=_ns(30.0),
            duration_ms=50.0,
            attributes={"url.path": "/api/experimental/usage/limits", "http.response.status_code": 200, "server.address": "127.0.0.1", "server.port": 44444},
        )
        self.assertEqual(_run_tr([lab_timeout, other_port_200]).status, "WARN")

        # #74 #6: opencode.json with windows: [] MUST NOT suppress unattributed timeout!
        (self.caches / "opencode.json").write_text(
            json.dumps({
                "instanceId": "opencode",
                "driver": "opencode",
                "enabled": True,
                "installed": True,
                "models": [],
                "version": "2.6.6",
                "status": "ready",
                "auth": {"status": "authenticated"},
                "checkedAt": (started_at + timedelta(seconds=40)).isoformat().replace("+00:00", "Z"),
                "usageLimits": {"checkedAt": (started_at + timedelta(seconds=40)).isoformat().replace("+00:00", "Z"), "windows": []},
            }),
            encoding="utf-8",
        )
        unattr_to = _make_span(
            "GET",
            tag="Interrupted",
            cause=f"{t3v.WS_SUBSCRIBE_INTERRUPT_MARKER}\n  at OpenCode2Client.usageLimits",
            trace_id="ua-t",
            span_id="ua-s",
            end_ns=_ns(20.0),
            duration_ms=5000.0,
            attributes={"url.path": "/api/experimental/usage/limits"},
        )
        self.assertEqual(_run_tr([unattr_to]).status, "WARN")

        # #74 #6: Coverage note negative controls (saw_pre_cutoff=True AND earliest at exact +60s -> NO coverage note).
        for p in list(self.logs.glob("*")):
            p.unlink()
        for fname, spans, m_off in (
            ("server.trace.ndjson.2", [_make_span("A", trace_id="c1", span_id="s1", end_ns=_ns(60.0))], 65.0),
            ("server.trace.ndjson.1", [_make_span("B", trace_id="c2", span_id="s2", end_ns=_ns(120.0))], 125.0),
            ("server.trace.ndjson", [_make_span("C", trace_id="c3", span_id="s3", end_ns=_ns(180.0))], 185.0),
        ):
            fp = self.logs / fname
            fp.write_text("\n".join(spans) + "\n", encoding="utf-8")
            ts = (started_at + timedelta(seconds=m_off)).timestamp()
            os.utime(fp, (ts, ts))
        with (
            mock.patch.object(t3v, "HOME", self.fake_home),
            mock.patch.object(t3v, "T3_HOME", self.t3_home),
            mock.patch.object(t3v, "USERDATA", self.userdata),
            mock.patch.object(t3v, "LOGS", self.logs),
            mock.patch.object(t3v, "CACHES", self.caches),
            mock.patch.object(t3v, "read_runtime_probe_env", return_value=({}, "server_proc")),
        ):
            res_60s = t3v.check_traces(rt, applied_patches=set())
        self.assertFalse(any("Coverage note" in d for d in res_60s.details), f"Exact +60s must not emit Coverage note: {res_60s.details}")

        # Pre-cutoff span present with earliest in-session at +600s -> NO coverage note!
        (self.logs / "server.trace.ndjson.2").write_text(
            "\n".join([
                _make_span("Pre", trace_id="pre", span_id="p0", end_ns=_ns(-10.0)),
                _make_span("Late", trace_id="l1", span_id="l1", end_ns=_ns(600.0)),
            ]) + "\n",
            encoding="utf-8",
        )
        with (
            mock.patch.object(t3v, "HOME", self.fake_home),
            mock.patch.object(t3v, "T3_HOME", self.t3_home),
            mock.patch.object(t3v, "USERDATA", self.userdata),
            mock.patch.object(t3v, "LOGS", self.logs),
            mock.patch.object(t3v, "CACHES", self.caches),
            mock.patch.object(t3v, "read_runtime_probe_env", return_value=({}, "server_proc")),
        ):
            res_prec = t3v.check_traces(rt, applied_patches=set())
        self.assertFalse(any("Coverage note" in d for d in res_prec.details), f"Pre-cutoff span must suppress Coverage note: {res_prec.details}")

    def test_round6_patch_pinning_relink_atomic_plasma_origin_cli_skills_json_iso_and_lock_gaps(self) -> None:
        # 1. Patch version pinning + check_patches edges (patches:None, tamper without overall_status, last_error on all applied).
        stale_status = {
            "package": "0.1.18_nightly.20261222.6600-1",
            "upstream_version": "0.1.18-nightly.20261222.6600",
            "patches": [{"id": "local-opencode-cold-start", "enabled": True, "applied": True}],
        }
        self.assertIsNone(
            t3v.extract_applied_patch_ids(
                stale_status,
                expected_raw_ver="0.1.18_nightly.20261222.6614-2",
                expected_pkg_ver="0.1.18-nightly.20261222.6614",
            )
        )
        self.assertEqual(
            t3v.extract_applied_patch_ids(
                stale_status,
                expected_raw_ver="0.1.18_nightly.20261222.6600-1",
                expected_pkg_ver="0.1.18-nightly.20261222.6600",
            ),
            {"local-opencode-cold-start"},
        )
        patches_bin = self.fake_home / ".local/bin/t3-patches"
        patches_bin.write_text("#!/bin/sh\n", encoding="utf-8")
        for payload, kw, exp_frag in (
            ({"patches": None}, {}, "patches must be a list"),
            ({"patches": [{"id": "p1", "enabled": True, "applied": True}], "latest_autofix_report": {"tamper_mutations": ["mut1"]}}, {}, "tamper guard alert"),
            ({"patches": [{"id": "p1", "enabled": True, "applied": True}], "last_error": {"error": "failed"}}, {}, "last background rebuild error"),
            (stale_status, {"expected_raw_ver": "0.1.18_nightly.20261222.6614-2", "expected_pkg_ver": "0.1.18-nightly.20261222.6614"}, "stale t3-patches status version"),
        ):
            with (
                mock.patch.object(t3v, "HOME", self.fake_home),
                mock.patch.object(t3v, "is_patches_lock_held", return_value=False),
                mock.patch.object(t3v, "is_autofix_lock_held", return_value=False),
            ):
                res_p = t3v.check_patches(patches_status=(0, payload, ""), runtime=None, **kw)
            self.assertEqual(res_p.status, "WARN", f"Expected WARN for {payload!r}: {res_p}")
            self.assertIn(exp_frag, res_p.summary)

        # 2. Atomic _relink_symlink_safely (ENOSPC preserves existing symlink!) + check_cli(do_fix=True) coverage + pkg_name=None + anchored version!
        orig_target = self.root / "orig-tgt"
        new_target = self.root / "new-tgt"
        orig_target.write_text("orig", encoding="utf-8")
        new_target.write_text("new", encoding="utf-8")
        existing_link = self.root / "existing-link"
        existing_link.symlink_to(orig_target)
        with mock.patch.object(t3v.os, "symlink", side_effect=OSError(errno.ENOSPC, "No space left")):
            ok_spc, _ = t3v._relink_symlink_safely(existing_link, new_target)
        self.assertFalse(ok_spc)
        self.assertTrue(existing_link.is_symlink())
        self.assertEqual(os.readlink(existing_link), str(orig_target))

        shim = self.t3_home / "bin/t3"
        shim.parent.mkdir(parents=True, exist_ok=True)
        app_bin = self.root / "t3-app"
        app_bin.write_text("#!/bin/sh\n", encoding="utf-8")
        os.chmod(app_bin, 0o755)
        shim.write_text(f"#!/bin/sh\napp='{app_bin}'\n", encoding="utf-8")
        os.chmod(shim, 0o755)
        local_t3 = self.fake_home / ".local/bin/t3"
        local_t3code = self.fake_home / ".local/bin/t3code"
        local_t3.symlink_to(self.root / "dangling-old")
        local_t3code.symlink_to("/usr/bin/t3code")
        # pkg_name=None MUST NOT clobber local_t3code when do_fix=True!
        with (
            mock.patch.object(t3v, "HOME", self.fake_home),
            mock.patch.object(t3v, "T3_HOME", self.t3_home),
            mock.patch.object(t3v, "run_cmd", return_value=(0, "t3 v0.1.18-nightly.20261222.6614", "")),
        ):
            res_cli_none = t3v.check_cli(None, "0.1.18-nightly.20261222.6614", do_fix=True)
        self.assertEqual(res_cli_none.status, "PASS", f"Expected PASS fixing local_t3: {res_cli_none}")
        self.assertEqual(local_t3.resolve(), shim.resolve())
        self.assertEqual(os.readlink(local_t3code), "/usr/bin/t3code")
        # With pkg_name="t3code-nightly-bin", do_fix=True relinks local_t3code -> /usr/bin/t3code-nightly (if present on host).
        with (
            mock.patch.object(t3v, "HOME", self.fake_home),
            mock.patch.object(t3v, "T3_HOME", self.t3_home),
            mock.patch.object(t3v, "run_cmd", return_value=(0, "t3 v0.1.17 (latest v0.1.18 available)", "")),
        ):
            res_cli_banner = t3v.check_cli("t3code-nightly-bin", "0.1.18", do_fix=True)
        self.assertEqual(res_cli_banner.status, "FAIL", f"Unanchored update banner must FAIL: {res_cli_banner}")
        if Path("/usr/bin/t3code-nightly").is_file():
            self.assertEqual(local_t3code.resolve(), Path("/usr/bin/t3code-nightly").resolve())

        # 3. Plasma notification markup escaping + entity-safe budget truncation + footer intact!
        nasty_body = ("<urlopen error & <dict>> " * 120)
        with (
            mock.patch.object(t3v.shutil, "which", return_value="/usr/bin/notify-send"),
            mock.patch.object(t3v, "run_cmd", return_value=(0, "", "")) as notif_mock,
        ):
            t3v.send_notification("FAIL", "0.1.18 <plain>", [t3v.CheckResult("server", "FAIL", nasty_body)])
        ncmd = notif_mock.call_args[0][0]
        ntitle, nbody = ncmd[-2], ncmd[-1]
        self.assertIn("<plain>", ntitle)  # title is plain text
        self.assertNotIn("<urlopen", nbody)
        self.assertIn("&lt;urlopen error &amp; &lt;dict&gt;&gt;", nbody)
        self.assertLessEqual(len(nbody), 1500)
        self.assertTrue(nbody.endswith("\nRun: t3-verify"))
        # No bisected entity before "..."
        before_dots = nbody.split("...", 1)[0]
        last_amp = before_dots.rfind("&")
        if last_amp != -1:
            self.assertIn(";", before_dots[last_amp:])

        # 4. check_server strict loopback origin + credential redaction + IPv6 [::1] fallback!
        for bad_origin in (
            "file:///etc/passwd",
            "http://10.0.0.1:3773",
            "http://user:SEC_PASS@127.0.0.1:3773/?token=SEC_TOK",
            "http://127.0.0.1:0",
            "http://127.0.0.1:70000",
        ):
            with (
                mock.patch.object(t3v, "is_server_running", return_value=True),
                mock.patch.object(t3v.urllib.request, "urlopen", side_effect=AssertionError("must not open bad origin")),
            ):
                res_bo = t3v.check_server({"pid": 1, "origin": bad_origin, "serverVersion": "0.1.18"}, "0.1.18")
            self.assertEqual(res_bo.status, "FAIL", f"Expected FAIL for origin={bad_origin!r}")
            self.assertNotIn("SEC_PASS", res_bo.summary)
            self.assertNotIn("SEC_TOK", res_bo.summary)

        opened_urls: list[str] = []

        class _FakeResp:
            status = 200
            def __enter__(self) -> Any:
                return self
            def __exit__(self, *a: Any) -> None:
                pass

        with (
            mock.patch.object(t3v, "is_server_running", return_value=True),
            mock.patch.object(t3v.urllib.request, "urlopen", side_effect=lambda req, timeout=5: opened_urls.append(req.full_url) or _FakeResp()),
        ):
            res_v6 = t3v.check_server({"pid": 1, "host": "::1", "port": 3773, "serverVersion": "0.1.18"}, "0.1.18")
        self.assertEqual(res_v6.status, "PASS")
        self.assertEqual(opened_urls, ["http://[::1]:3773/"])

        # 5. CLI error redaction, terminal ANSI stripping in format_report, get_package_install_time OverflowError,
        #    strict parse_iso_utc, read_json_dict NaN/deep-nesting/5000-digit, run_cmd invalid UTF-8, run_live_probes reply, check_skills count.
        red_err = t3v._sanitize_cli_error('{"error": {"code": "E_AUTH", "message": "failed"}, "secret": "SEC_JSON_VAL"}')
        self.assertNotIn("SEC_JSON_VAL", red_err)
        self.assertIn("E_AUTH", red_err)
        rep_ansi = t3v.format_report(
            [t3v.CheckResult("server", "FAIL", "bad \x1b]0;pwn\x07 \x1b[2J text")],
            "FAIL",
            "pkg",
            "1.0",
            "1.0",
            color=True,
        )
        self.assertNotIn("]0;pwn", rep_ansi)
        self.assertNotIn("[2J", rep_ansi)
        self.assertIn("\x1b[31m[FAIL]\x1b[0m", rep_ansi)

        # OverflowError in get_package_install_time (%INSTALLDATE% = 10**19)
        fake_desc = self.root / "desc"
        fake_desc.write_text("%INSTALLDATE%\n10000000000000000000\n", encoding="utf-8")
        orig_path = t3v.Path
        with mock.patch.object(t3v, "Path", side_effect=lambda p: fake_desc if "/var/lib/pacman/local/" in str(p) else orig_path(p)):
            self.assertIsNone(t3v.get_package_install_time("t3code-nonexistent-pkg", "1-1"))

        self.assertIsNone(t3v.parse_iso_utc("2026-12-22X09:00:00Z"))
        self.assertIsNotNone(t3v.parse_iso_utc("2026-12-22 09:00:00"))
        self.assertIsNotNone(t3v.parse_iso_utc("2026-12-22t09:00:00z"))

        for bad_j in ("NaN", '{"a": Infinity}', ("[" * 2000) + ("]" * 2000), '{"n": ' + ("9" * 5000) + "}"):
            jp = self.root / "bad.json"
            jp.write_text(bad_j, encoding="utf-8")
            self.assertIsNone(t3v.read_json_dict(jp), f"read_json_dict must reject {bad_j[:20]!r}")

        rc_utf, out_utf, _ = t3v.run_cmd([sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'ok\\xffend')"], timeout=5)
        self.assertEqual(rc_utf, 0)
        self.assertEqual(out_utf, "ok\ufffdend")

        # check_skills requires hermes_user_count + non-bool int count + list extra_local
        fake_cur = self.root / "skill_curator.py"
        fake_cur.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
        for bad_sk in (
            '{"antigravity": {"count": 1, "missing_from_hermes": [], "content_drift_vs_hermes": [], "oversized_gt_24kb": []}}',
            '{"hermes_user_count": 1, "antigravity": {"count": false, "missing_from_hermes": [], "content_drift_vs_hermes": [], "oversized_gt_24kb": []}}',
            '{"hermes_user_count": 1, "antigravity": {"count": 1, "extra_local": "bad", "missing_from_hermes": [], "content_drift_vs_hermes": [], "oversized_gt_24kb": []}}',
        ):
            with mock.patch.object(t3v, "SKILL_CURATOR", fake_cur), mock.patch.object(t3v, "run_cmd", return_value=(0, bad_sk, "")):
                self.assertEqual(t3v.check_skills().status, "WARN", f"Expected WARN for {bad_sk!r}")

        # run_live_probes rejects refusal / non-string reply!
        db_lp = self.userdata / "statev2.sqlite"
        con = t3v.sqlite3.connect(str(db_lp))
        try:
            con.execute("CREATE TABLE projection_projects (project_id TEXT, deleted_at TEXT)")
            con.execute("INSERT INTO projection_projects VALUES ('p1', NULL)")
            con.commit()
        finally:
            con.close()
        (self.caches / "antigravity.json").write_text(
            json.dumps({
                "instanceId": "antigravity",
                "driver": "antigravity",
                "enabled": True,
                "installed": True,
                "version": "1.6.2",
                "models": [{"slug": "gemini-helium"}],
            }),
            encoding="utf-8",
        )
        for bad_reply in (["T3_AG_OK"], "I cannot reply with T3_AG_OK"):
            with (
                mock.patch.object(t3v, "HOME", self.fake_home),
                mock.patch.object(t3v, "T3_HOME", self.t3_home),
                mock.patch.object(t3v, "USERDATA", self.userdata),
                mock.patch.object(t3v, "CACHES", self.caches),
                mock.patch.object(t3v, "run_cmd", return_value=(0, json.dumps({"status": "completed", "reply": bad_reply}), "")),
            ):
                self.assertEqual(t3v.run_live_probes().status, "FAIL", f"Must reject reply={bad_reply!r}")

        # 6. #70 M3 + L2: --on-update with LAST_CHECKED_FILE="[]", /dev/null S_ISREG lock refusal + 0 state files written +
        #    stateless _fallback_harness_notify(no_state=True), and flock BlockingIOError contention retry!
        state_dir = self.root / "st6"
        state_dir.mkdir()
        lc_file = state_dir / "last-checked.json"
        lc_file.write_text("[]", encoding="utf-8")
        rep_txt = state_dir / "last-report.txt"
        rep_json = state_dir / "last-report.json"
        hn_calls: list[bool] = []
        rt_run = {"pid": 1, "startedAt": "2026-12-22T09:00:00Z", "serverVersion": "0.1.18-nightly.20261222.6614"}
        out_b, err_b = io.StringIO(), io.StringIO()
        patches = [
            mock.patch.object(sys, "argv", ["t3-verify", "--on-update", "--wait-startup", "0"]),
            mock.patch.object(sys, "stdout", out_b),
            mock.patch.object(sys, "stderr", err_b),
            mock.patch.object(t3v, "HOME", self.fake_home),
            mock.patch.object(t3v, "T3_HOME", self.t3_home),
            mock.patch.object(t3v, "USERDATA", self.userdata),
            mock.patch.object(t3v, "STATE_DIR", state_dir),
            mock.patch.object(t3v, "LOCK_FILE", Path("/dev/null")),  # S_ISREG fails cleanly!
            mock.patch.object(t3v, "PACMAN_DB_LOCK", self.root / "no-pac.lck"),
            mock.patch.object(t3v, "LAST_CHECKED_FILE", lc_file),
            mock.patch.object(t3v, "LAST_REPORT_TXT", rep_txt),
            mock.patch.object(t3v, "LAST_REPORT_JSON", rep_json),
            mock.patch.object(t3v, "get_installed_packages", return_value={"t3code-nightly-bin": "0.1.18_nightly.20261222.6614-2"}),
            mock.patch.object(t3v, "get_server_runtime", return_value=rt_run),
            mock.patch.object(t3v, "is_server_running", return_value=True),
            mock.patch.object(t3v, "is_server_predating_package", return_value=False),
            mock.patch.object(t3v, "fetch_patches_status", return_value=(0, {"patches": []}, "")),
            mock.patch.object(t3v, "check_package", return_value=(t3v.CheckResult("package", "PASS", "ok"), "t3code-nightly-bin", "0.1.18-nightly.20261222.6614")),
            mock.patch.object(t3v, "check_cli", return_value=t3v.CheckResult("cli", "PASS", "ok")),
            mock.patch.object(t3v, "check_server", return_value=t3v.CheckResult("server", "PASS", "ok")),
            mock.patch.object(t3v, "check_database", return_value=t3v.CheckResult("database", "PASS", "ok")),
            mock.patch.object(t3v, "check_settings", return_value=t3v.CheckResult("settings", "PASS", "ok")),
            mock.patch.object(t3v, "check_providers", return_value=t3v.CheckResult("providers", "PASS", "ok")),
            mock.patch.object(t3v, "check_traces", return_value=t3v.CheckResult("traces", "PASS", "ok")),
            mock.patch.object(t3v, "check_integrations", return_value=t3v.CheckResult("integrations", "PASS", "ok")),
            mock.patch.object(t3v, "check_skills", return_value=t3v.CheckResult("skills", "PASS", "ok")),
            mock.patch.object(t3v, "check_patches", return_value=t3v.CheckResult("patches", "PASS", "ok")),
            mock.patch.object(t3v, "send_notification"),
            mock.patch.object(t3v, "_fallback_harness_notify", side_effect=lambda res, no_state=False: hn_calls.append(no_state)),
        ]
        with contextlib.ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            rc_devnull = t3v.main()
        self.assertEqual(rc_devnull, 0)
        self.assertIn("not a regular file", err_b.getvalue())
        self.assertFalse(rep_txt.exists())
        self.assertFalse(rep_json.exists())
        self.assertEqual(lc_file.read_text(encoding="utf-8"), "[]")
        self.assertEqual(hn_calls, [True])

        # Lock contention test: first flock(LOCK_EX|LOCK_NB) raises BlockingIOError -> stderr wait msg + blocking retry!
        flock_calls: list[int] = []

        def _fake_flock(fd: int, op: int) -> None:
            flock_calls.append(op)
            if len(flock_calls) == 1:
                raise BlockingIOError(errno.EAGAIN, "busy")

        err_c = io.StringIO()
        patches_c = [
            mock.patch.object(sys, "argv", ["t3-verify"]),
            mock.patch.object(sys, "stdout", io.StringIO()),
            mock.patch.object(sys, "stderr", err_c),
            mock.patch.object(t3v, "HOME", self.fake_home),
            mock.patch.object(t3v, "T3_HOME", self.t3_home),
            mock.patch.object(t3v, "USERDATA", self.userdata),
            mock.patch.object(t3v, "STATE_DIR", state_dir),
            mock.patch.object(t3v, "LOCK_FILE", state_dir / "contend.lock"),
            mock.patch.object(t3v, "LAST_CHECKED_FILE", state_dir / "lc2.json"),
            mock.patch.object(t3v, "LAST_REPORT_TXT", state_dir / "lr2.txt"),
            mock.patch.object(t3v, "LAST_REPORT_JSON", state_dir / "lr2.json"),
            mock.patch.object(t3v.fcntl, "flock", side_effect=_fake_flock),
            mock.patch.object(t3v, "get_installed_packages", return_value={}),
            mock.patch.object(t3v, "get_server_runtime", return_value=None),
            mock.patch.object(t3v, "is_server_running", return_value=False),
            mock.patch.object(t3v, "fetch_patches_status", return_value=(0, {"patches": []}, "")),
            mock.patch.object(t3v, "check_package", return_value=(t3v.CheckResult("package", "PASS", "ok"), None, None)),
            mock.patch.object(t3v, "check_cli", return_value=t3v.CheckResult("cli", "PASS", "ok")),
            mock.patch.object(t3v, "check_server", return_value=t3v.CheckResult("server", "PASS", "ok")),
            mock.patch.object(t3v, "check_database", return_value=t3v.CheckResult("database", "PASS", "ok")),
            mock.patch.object(t3v, "check_settings", return_value=t3v.CheckResult("settings", "PASS", "ok")),
            mock.patch.object(t3v, "check_providers", return_value=t3v.CheckResult("providers", "PASS", "ok")),
            mock.patch.object(t3v, "check_traces", return_value=t3v.CheckResult("traces", "PASS", "ok")),
            mock.patch.object(t3v, "check_integrations", return_value=t3v.CheckResult("integrations", "PASS", "ok")),
            mock.patch.object(t3v, "check_skills", return_value=t3v.CheckResult("skills", "PASS", "ok")),
            mock.patch.object(t3v, "check_patches", return_value=t3v.CheckResult("patches", "PASS", "ok")),
        ]
        with contextlib.ExitStack() as stack:
            for p in patches_c:
                stack.enter_context(p)
            rc_contend = t3v.main()
        self.assertEqual(rc_contend, 0)
        self.assertIn("waiting for another t3-verify run", err_c.getvalue())
        self.assertEqual(flock_calls[:2], [t3v.fcntl.LOCK_EX | t3v.fcntl.LOCK_NB, t3v.fcntl.LOCK_EX])


class TestRound7Hardening(unittest.TestCase):
    """Round 7 final Wave 3 surgical polish: renameat2 rollback, required cache schema, redaction, OpenCode correlation, NUL stalls, WHATWG URL, ISO offsets, CLI --project= & --."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.fake_home = self.root / "home"
        self.t3_home = self.fake_home / ".t3"
        self.userdata = self.t3_home / "userdata"
        self.caches = self.t3_home / "caches"
        self.logs = self.userdata / "logs"
        self.local_bin = self.fake_home / ".local/bin"
        for d in (self.userdata, self.caches, self.logs, self.local_bin):
            d.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _valid_cache(self, prov: str, *, checked_at: str, **extra: Any) -> dict[str, Any]:
        d: dict[str, Any] = {
            "instanceId": prov,
            "driver": prov,
            "enabled": True,
            "installed": True,
            "models": [{"slug": "gemini-helium" if prov == "antigravity" else "m1"}],
            "version": "1.0.0",
            "status": "ready",
            "auth": {"status": "authenticated"},
            "checkedAt": checked_at,
        }
        if prov in t3v.QUOTA_PROVIDERS:
            d["usageLimits"] = {
                "checkedAt": checked_at,
                "windows": [{"id": "five_hour", "kind": "session", "label": "Session", "usedPercent": 10}],
            }
        d.update(extra)
        return d

    def test_round7_relink_renameat2_rollback_fallback_antigravity_and_launcher_guard(self) -> None:
        # 1. Live renameat2(RENAME_EXCHANGE) happy path + concurrent regular-file replacement rollback!
        orig_tgt = self.root / "orig-tgt"
        new_tgt = self.root / "new-tgt"
        orig_tgt.write_text("orig", encoding="utf-8")
        new_tgt.write_text("new", encoding="utf-8")
        lnk = self.root / "my-link"
        lnk.symlink_to(orig_tgt)
        ok, err = t3v._relink_symlink_safely(lnk, new_tgt)
        self.assertTrue(ok, f"Expected atomic relink success, got {err!r}")
        self.assertTrue(lnk.is_symlink())
        self.assertEqual(os.readlink(lnk), str(new_tgt))
        self.assertEqual([p.name for p in self.root.glob(".my-link.tmp.*")], [])

        # Concurrent TOCTOU: right before renameat2 executes, another process replaces lnk with a regular file!
        real_exchange = t3v._renameat2_exchange
        injected = {"done": False}

        def _racy_exchange(dir_fd: int, src_name: str, dst_name: str) -> None:
            if not injected["done"]:
                injected["done"] = True
                os.unlink(dst_name, dir_fd=dir_fd)
                fd_reg = os.open(dst_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=dir_fd)
                try:
                    os.write(fd_reg, b"precious-user-data")
                finally:
                    os.close(fd_reg)
            real_exchange(dir_fd, src_name, dst_name)

        with mock.patch.object(t3v, "_renameat2_exchange", side_effect=_racy_exchange):
            ok_race, err_race = t3v._relink_symlink_safely(lnk, orig_tgt)
        self.assertFalse(ok_race)
        self.assertIn("concurrently replaced non-symlink", err_race)
        self.assertFalse(lnk.is_symlink())
        self.assertEqual(lnk.read_bytes(), b"precious-user-data")
        self.assertEqual([p.name for p in self.root.glob(".my-link.tmp.*")], [])

        # 2. renameat2 ENOSYS fallback -> os.replace succeeds; os.replace EIO cleans temp & preserves symlink; EACCES preserves symlink; ENOENT retries symlink!
        lnk.unlink()
        lnk.symlink_to(orig_tgt)
        with mock.patch.object(t3v, "_renameat2_exchange", side_effect=OSError(errno.ENOSYS, "no renameat2")):
            ok_fb, err_fb = t3v._relink_symlink_safely(lnk, new_tgt)
        self.assertTrue(ok_fb, f"ENOSYS fallback must succeed, got {err_fb!r}")
        self.assertEqual(os.readlink(lnk), str(new_tgt))

        with (
            mock.patch.object(t3v, "_renameat2_exchange", side_effect=OSError(errno.ENOSYS, "no renameat2")),
            mock.patch.object(t3v.os, "replace", side_effect=OSError(errno.EIO, "disk error")),
        ):
            ok_rep_fail, _ = t3v._relink_symlink_safely(lnk, orig_tgt)
        self.assertFalse(ok_rep_fail)
        self.assertEqual(os.readlink(lnk), str(new_tgt))
        self.assertEqual([p.name for p in self.root.glob(".my-link.tmp.*")], [])

        with mock.patch.object(t3v, "_renameat2_exchange", side_effect=OSError(errno.EACCES, "denied")):
            ok_acc, _ = t3v._relink_symlink_safely(lnk, orig_tgt)
        self.assertFalse(ok_acc)
        self.assertEqual(os.readlink(lnk), str(new_tgt))
        self.assertEqual([p.name for p in self.root.glob(".my-link.tmp.*")], [])

        def _vanish_then_enoent(dir_fd: int, src_name: str, dst_name: str) -> None:
            os.unlink(dst_name, dir_fd=dir_fd)
            raise OSError(errno.ENOENT, "vanished")

        with mock.patch.object(t3v, "_renameat2_exchange", side_effect=_vanish_then_enoent):
            ok_ent, err_ent = t3v._relink_symlink_safely(lnk, orig_tgt)
        self.assertTrue(ok_ent, f"ENOENT race retry must succeed, got {err_ent!r}")
        self.assertEqual(os.readlink(lnk), str(orig_tgt))

        # 3. Antigravity profile drifted symlink + ENOSPC preserves existing symlink intact (atomic relink, no unlink-before-symlink!)
        #    AND check_integrations(do_fix=True, pkg_name=None) MUST NOT rewrite or create launcher configs!
        gemini_cfg = self.fake_home / ".gemini/config"
        plugin_dir = gemini_cfg / "plugins/hermes-self-improvement"
        (gemini_cfg / "skills").mkdir(parents=True)
        (plugin_dir / "rules").mkdir(parents=True)
        (plugin_dir / "rules/AGENTS.md").write_text("# rules\n", encoding="utf-8")
        (gemini_cfg / "hooks.json").write_text("{}\n", encoding="utf-8")
        (gemini_cfg / "mcp_config.json").write_text("{}\n", encoding="utf-8")
        cfg_dir = self.userdata / "providers/antigravity/prof1/config"
        cfg_dir.mkdir(parents=True)
        (cfg_dir / "skills.json").write_text(json.dumps({"directories": [str((gemini_cfg / "skills").resolve())]}), encoding="utf-8")
        (cfg_dir / "plugins").symlink_to(gemini_cfg / "plugins")
        (cfg_dir / "hooks.json").symlink_to(gemini_cfg / "hooks.json")
        old_mcp = self.root / "old-mcp.json"
        old_mcp.write_text('{"old": 1}\n', encoding="utf-8")
        (cfg_dir / "mcp_config.json").symlink_to(old_mcp)
        (cfg_dir / "config.json").write_text(json.dumps({"plugins": {"hermes-self-improvement": {"enabled": True}}}), encoding="utf-8")
        for rl in (
            self.fake_home / ".claude/CLAUDE.md",
            self.fake_home / ".codex/AGENTS.md",
            self.fake_home / ".config/opencode/AGENTS.md",
            self.fake_home / ".pi/agent/AGENTS.md",
        ):
            rl.parent.mkdir(parents=True, exist_ok=True)
            rl.symlink_to(plugin_dir / "rules/AGENTS.md")
        for pf in (
            self.fake_home / ".config/opencode/plugins/hermes-self-improvement.js",
            self.fake_home / ".pi/agent/extensions/hermes-self-improvement.ts",
        ):
            pf.parent.mkdir(parents=True, exist_ok=True)
            pf.write_text("// ok\n", encoding="utf-8")
        for hf in (self.fake_home / ".claude/settings.json", self.fake_home / ".codex/hooks.json"):
            hf.parent.mkdir(parents=True, exist_ok=True)
            hf.write_text("hook_claude_codex_session_start.py hook_claude_codex_stop_review.py", encoding="utf-8")
        env_conf = self.fake_home / ".config/environment.d/50-t3code-probes.conf"
        env_conf.parent.mkdir(parents=True, exist_ok=True)
        env_conf.write_text("T3CODE_DESKTOP_LAUNCHER_PATH=/usr/bin/t3code\n", encoding="utf-8")

        with (
            mock.patch.object(t3v, "HOME", self.fake_home),
            mock.patch.object(t3v, "USERDATA", self.userdata),
            mock.patch.object(t3v, "CACHES", self.caches),
            mock.patch.object(t3v, "GEMINI_CONFIG", gemini_cfg),
            mock.patch.object(t3v, "PLUGIN_DIR", plugin_dir),
            mock.patch.object(t3v.os, "symlink", side_effect=OSError(errno.ENOSPC, "No space left")),
        ):
            res_ag_spc = t3v.check_integrations(do_fix=True, pkg_name=None)
        self.assertEqual(res_ag_spc.status, "FAIL")
        self.assertTrue((cfg_dir / "mcp_config.json").is_symlink(), "ENOSPC must preserve existing Antigravity symlink!")
        self.assertEqual(os.readlink(cfg_dir / "mcp_config.json"), str(old_mcp))
        # pkg_name=None MUST leave 50-t3code-probes.conf untouched and NOT create fish conf!
        self.assertEqual(env_conf.read_text(encoding="utf-8"), "T3CODE_DESKTOP_LAUNCHER_PATH=/usr/bin/t3code\n")
        self.assertFalse((self.fake_home / ".config/fish/conf.d/t3code-probes.fish").exists())

        # Fix mcp_config.json and re-run with pkg_name=None -> PASS and launcher conf still untouched!
        (cfg_dir / "mcp_config.json").unlink()
        (cfg_dir / "mcp_config.json").symlink_to(gemini_cfg / "mcp_config.json")
        with (
            mock.patch.object(t3v, "HOME", self.fake_home),
            mock.patch.object(t3v, "USERDATA", self.userdata),
            mock.patch.object(t3v, "CACHES", self.caches),
            mock.patch.object(t3v, "GEMINI_CONFIG", gemini_cfg),
            mock.patch.object(t3v, "PLUGIN_DIR", plugin_dir),
        ):
            res_none_pkg = t3v.check_integrations(do_fix=True, pkg_name=None)
        self.assertEqual(res_none_pkg.status, "PASS", f"Expected PASS when pkg_name=None skips launcher section, got {res_none_pkg}")
        self.assertEqual(env_conf.read_text(encoding="utf-8"), "T3CODE_DESKTOP_LAUNCHER_PATH=/usr/bin/t3code\n")

        # 4. #86 survivor 1 (split into 2 independent sub-cases so mutating EITHER `status = "FAIL"` branch fails!):
        shim = self.t3_home / "bin/t3"
        shim.parent.mkdir(parents=True, exist_ok=True)
        app_bin = self.root / "t3-app"
        app_bin.write_text("#!/bin/sh\n", encoding="utf-8")
        os.chmod(app_bin, 0o755)
        shim.write_text(f"#!/bin/sh\napp='{app_bin}'\n", encoding="utf-8")
        os.chmod(shim, 0o755)
        local_t3 = self.local_bin / "t3"
        local_t3code = self.local_bin / "t3code"

        # Sub-case A: regular file at ~/.local/bin/t3 alone (pkg_name=None skips local_t3code) -> FAIL & preserved!
        local_t3.write_text("# custom t3 wrapper\n", encoding="utf-8")
        with (
            mock.patch.object(t3v, "HOME", self.fake_home),
            mock.patch.object(t3v, "T3_HOME", self.t3_home),
            mock.patch.object(t3v, "run_cmd", return_value=(0, "t3 v0.1.18", "")),
        ):
            res_cli_t3 = t3v.check_cli(None, "0.1.18", do_fix=True)
        self.assertEqual(res_cli_t3.status, "FAIL", f"Regular file at ~/.local/bin/t3 must FAIL under --fix: {res_cli_t3}")
        self.assertFalse(local_t3.is_symlink())
        self.assertEqual(local_t3.read_text(encoding="utf-8"), "# custom t3 wrapper\n")

        # Sub-case B: valid ~/.local/bin/t3 symlink + regular file at ~/.local/bin/t3code alone -> FAIL & preserved!
        local_t3.unlink()
        local_t3.symlink_to(shim)
        local_t3code.write_text("# custom t3code wrapper\n", encoding="utf-8")
        fake_desktop_bin = self.root / "fake-t3code-nightly"
        fake_desktop_bin.write_text("#!/bin/sh\n", encoding="utf-8")
        real_path_cls = t3v.Path

        def _fake_path(p: Any, *rest: Any) -> Path:
            if not rest and str(p) == "/usr/bin/t3code-nightly":
                return fake_desktop_bin
            return real_path_cls(p, *rest)

        with (
            mock.patch.object(t3v, "HOME", self.fake_home),
            mock.patch.object(t3v, "T3_HOME", self.t3_home),
            mock.patch.object(t3v, "Path", side_effect=_fake_path),
            mock.patch.object(t3v, "run_cmd", return_value=(0, "t3 v0.1.18", "")),
        ):
            res_cli_t3code = t3v.check_cli("t3code-nightly-bin", "0.1.18", do_fix=True)
        self.assertEqual(res_cli_t3code.status, "FAIL", f"Regular file at ~/.local/bin/t3code must FAIL under --fix: {res_cli_t3code}")
        self.assertFalse(local_t3code.is_symlink())
        self.assertEqual(local_t3code.read_text(encoding="utf-8"), "# custom t3code wrapper\n")

    def test_round7_provider_cache_schema_cold_quota_live_probes_and_traces_cache(self) -> None:
        started_at = datetime(2026, 12, 22, 9, 0, 0, tzinfo=timezone.utc)
        now_utc = started_at + timedelta(seconds=60)
        rt = {"pid": 123, "startedAt": started_at.isoformat().replace("+00:00", "Z"), "serverVersion": "0.1.18"}

        class _FrozenDT(datetime):
            @classmethod
            def now(cls, tz: Any = None) -> datetime:
                return now_utc if tz is not None else now_utc.replace(tzinfo=None)

        def _iso(off: float) -> str:
            return (started_at + timedelta(seconds=off)).isoformat().replace("+00:00", "Z")

        def _write_all(overrides: dict[str, dict[str, Any]] | None = None, *, drop_keys: dict[str, list[str]] | None = None) -> None:
            for p in t3v.CORE_PROVIDERS:
                d = self._valid_cache(p, checked_at=_iso(15.0))
                if overrides and p in overrides:
                    d.update(overrides[p])
                if drop_keys and p in drop_keys:
                    for k in drop_keys[p]:
                        d.pop(k, None)
                (self.caches / f"{p}.json").write_text(json.dumps(d), encoding="utf-8")

        # 1. Missing any of the 6 required ServerProvider fields -> FAIL in check_providers & False in all_providers_ready_since;
        #    version=None is allowed (Schema.NullOr(TrimmedNonEmptyString)), while version="" / 123 fails.
        for req_key in ("instanceId", "driver", "enabled", "installed", "models", "version"):
            _write_all(drop_keys={"codex": [req_key]})
            with (
                mock.patch.object(t3v, "CACHES", self.caches),
                mock.patch.object(t3v, "USERDATA", self.userdata),
                mock.patch.object(t3v, "datetime", _FrozenDT),
                mock.patch.object(t3v, "read_runtime_probe_env", return_value=({}, "server_proc")),
            ):
                res_req = t3v.check_providers(rt, server_alive=True, applied_patches=set())
                self.assertEqual(res_req.status, "FAIL", f"Missing {req_key} must FAIL: {res_req}")
                self.assertFalse(t3v.all_providers_ready_since(started_at))

        _write_all({"codex": {"version": None}})
        with (
            mock.patch.object(t3v, "CACHES", self.caches),
            mock.patch.object(t3v, "USERDATA", self.userdata),
            mock.patch.object(t3v, "datetime", _FrozenDT),
            mock.patch.object(t3v, "read_runtime_probe_env", return_value=({}, "server_proc")),
        ):
            self.assertEqual(t3v.check_providers(rt, server_alive=True, applied_patches=set()).status, "PASS")

        for bad_ver in ("", "   ", 123):
            _write_all({"codex": {"version": bad_ver}})
            with (
                mock.patch.object(t3v, "CACHES", self.caches),
                mock.patch.object(t3v, "USERDATA", self.userdata),
                mock.patch.object(t3v, "datetime", _FrozenDT),
                mock.patch.object(t3v, "read_runtime_probe_env", return_value=({}, "server_proc")),
            ):
                self.assertEqual(t3v.check_providers(rt, server_alive=True, applied_patches=set()).status, "FAIL")

        # 2. Non-ready cache identity mismatch -> FAIL; disabled Codex cold catalog warning -> FAIL (not WARN!);
        #    Antigravity cold health timeout with usageLimits: None -> FAIL for BOTH server_alive=True and False;
        #    server_alive=False + unavailable missing checkedAt -> FAIL (#86 survivor 3).
        _write_all({"codex": {"instanceId": "WRONG", "status": "error", "auth": {"status": "unknown"}, "message": "timed out"}})
        with (
            mock.patch.object(t3v, "CACHES", self.caches),
            mock.patch.object(t3v, "USERDATA", self.userdata),
            mock.patch.object(t3v, "datetime", _FrozenDT),
            mock.patch.object(t3v, "read_runtime_probe_env", return_value=({}, "server_proc")),
        ):
            res_nr_id = t3v.check_providers(rt, server_alive=True, applied_patches=set())
        self.assertEqual(res_nr_id.status, "FAIL")
        self.assertIn("instanceId mismatch", res_nr_id.summary)

        _write_all({
            "codex": {
                "enabled": False,
                "status": "warning",
                "auth": {"status": "authenticated"},
                "message": "Codex did not return its model catalog in time.",
                "checkedAt": _iso(20.0),
            }
        })
        with (
            mock.patch.object(t3v, "CACHES", self.caches),
            mock.patch.object(t3v, "USERDATA", self.userdata),
            mock.patch.object(t3v, "datetime", _FrozenDT),
            mock.patch.object(t3v, "read_runtime_probe_env", return_value=({"T3CODE_CODEX_PROBE_TIMEOUT_MS": "60000"}, "server_proc")),
        ):
            res_dis_cx = t3v.check_providers(rt, server_alive=True, applied_patches=set())
        self.assertEqual(res_dis_cx.status, "FAIL", f"Disabled Codex must FAIL, not cold-start WARN: {res_dis_cx}")

        _write_all({
            "antigravity": {
                "status": "error",
                "auth": {"status": "unknown"},
                "message": "Antigravity did not respond within 90s.",
                "checkedAt": _iso(20.0),
                "usageLimits": None,
            }
        })
        for alive_flag in (True, False):
            with (
                mock.patch.object(t3v, "CACHES", self.caches),
                mock.patch.object(t3v, "USERDATA", self.userdata),
                mock.patch.object(t3v, "datetime", _FrozenDT),
                mock.patch.object(t3v, "read_runtime_probe_env", return_value=({}, "server_proc")),
            ):
                res_ag_ul = t3v.check_providers(rt, server_alive=alive_flag, applied_patches=set())
            self.assertEqual(res_ag_ul.status, "FAIL", f"Malformed usageLimits during cold timeout must FAIL (alive={alive_flag}): {res_ag_ul}")
            self.assertIn("malformed usageLimits", res_ag_ul.summary)

        _write_all({
            "opencode": {
                "usageLimits": {"windows": [], "unavailable": {"reason": "probeFailed", "message": "err"}},
            }
        })
        with (
            mock.patch.object(t3v, "CACHES", self.caches),
            mock.patch.object(t3v, "USERDATA", self.userdata),
            mock.patch.object(t3v, "datetime", _FrozenDT),
            mock.patch.object(t3v, "read_runtime_probe_env", return_value=({}, "server_proc")),
        ):
            res_stop_mchk = t3v.check_providers(rt, server_alive=False, applied_patches=set())
        self.assertEqual(res_stop_mchk.status, "FAIL", f"Stopped server missing checkedAt on unavailable must FAIL: {res_stop_mchk}")

        # 3. check_traces OpenCode cache recovery requires status=="ready", auth=="authenticated", fresh top-level checkedAt, and valid cache identity!
        cutoff_ns = int(started_at.timestamp() * 1_000_000_000)
        oc_to = _make_span(
            "GET",
            tag="Interrupted",
            cause=f"{t3v.WS_SUBSCRIBE_INTERRUPT_MARKER}\n  at OpenCode2Client.usageLimits",
            trace_id="oc-c",
            span_id="oc-s",
            end_ns=cutoff_ns + 20_000_000_000,
            duration_ms=5000.0,
            attributes={"http.request.method": "GET", "url.path": "/api/experimental/usage/limits"},
        )
        (self.logs / "server.trace.ndjson").write_text(oc_to + "\n", encoding="utf-8")
        bad_oc_caches = [
            self._valid_cache("opencode", checked_at=_iso(40.0), status="error"),
            self._valid_cache("opencode", checked_at=_iso(40.0), auth={"status": "unauthenticated"}),
            self._valid_cache("opencode", checked_at="1970-01-01T00:00:00Z", usageLimits={"checkedAt": _iso(40.0), "windows": [{"id": "w", "kind": "session", "label": "S", "usedPercent": 1}]}),
            self._valid_cache("opencode", checked_at=_iso(70.0), usageLimits={"checkedAt": _iso(40.0), "windows": [{"id": "w", "kind": "session", "label": "S", "usedPercent": 1}]}),
            {k: v for k, v in self._valid_cache("opencode", checked_at=_iso(40.0)).items() if k != "models"},
        ]
        for bad_oc in bad_oc_caches:
            (self.caches / "opencode.json").write_text(json.dumps(bad_oc), encoding="utf-8")
            with (
                mock.patch.object(t3v, "HOME", self.fake_home),
                mock.patch.object(t3v, "T3_HOME", self.t3_home),
                mock.patch.object(t3v, "USERDATA", self.userdata),
                mock.patch.object(t3v, "LOGS", self.logs),
                mock.patch.object(t3v, "CACHES", self.caches),
                mock.patch.object(t3v, "datetime", _FrozenDT),
                mock.patch.object(t3v, "read_runtime_probe_env", return_value=({}, "server_proc")),
            ):
                res_tr_oc = t3v.check_traces(rt, applied_patches=set())
            self.assertEqual(res_tr_oc.status, "WARN", f"Bad opencode cache must not suppress timeout: {bad_oc!r} -> {res_tr_oc}")

        # 4. run_live_probes enforces _validate_provider_cache_identity(require_active=True) BEFORE invoking t3 thread start!
        db_p = self.userdata / "statev2.sqlite"
        con = t3v.sqlite3.connect(str(db_p))
        try:
            con.execute("CREATE TABLE projection_projects (project_id TEXT, deleted_at TEXT)")
            con.execute("INSERT INTO projection_projects VALUES ('p1', NULL)")
            con.commit()
        finally:
            con.close()
        for p in list(self.caches.glob("*.json")):
            p.unlink()
        for bad_ov in ({"instanceId": "WRONG"}, {"driver": "codex"}, {"enabled": False}, {"installed": False}):
            (self.caches / "antigravity.json").write_text(
                json.dumps(self._valid_cache("antigravity", checked_at=_iso(15.0), **bad_ov)),
                encoding="utf-8",
            )
            with (
                mock.patch.object(t3v, "HOME", self.fake_home),
                mock.patch.object(t3v, "T3_HOME", self.t3_home),
                mock.patch.object(t3v, "USERDATA", self.userdata),
                mock.patch.object(t3v, "CACHES", self.caches),
                mock.patch.object(t3v, "run_cmd") as lp_mock,
            ):
                res_lp = t3v.run_live_probes()
            self.assertEqual(res_lp.status, "FAIL", f"Expected FAIL for live_probes cache {bad_ov!r}: {res_lp}")
            self.assertEqual(lp_mock.call_count, 0, f"Must not run t3 thread start for bad cache {bad_ov!r}")

    def test_round7_sanitization_redaction_c1_server_host_and_cli_dash_project_id(self) -> None:
        # 1. _sanitize_cli_error redacts uppercase/non-HTTP URLs, @-in-password, short Bearer, Authorization/Proxy-Authorization/Cookie (incl. folded newlines), managementKey/accessKey/privateKey/passphrase!
        red_cases = [
            ("HTTP://user:SEC_PASS@127.0.0.1:3773/?k=SEC_TOK#f=SEC_FRAG", ("SEC_PASS", "SEC_TOK", "SEC_FRAG")),
            ("ws://user:SEC_WSP@127.0.0.1:3773/?key=SEC_WSK", ("SEC_WSP", "SEC_WSK")),
            ("http://user:SEC@PASS@127.0.0.1:3773/", ("SEC", "PASS")),
            ("HTTPS://u:SEC_UP@host.example/path?a=SEC_Q", ("SEC_UP", "SEC_Q")),
            ('Error: {"managementKey": "SEC_MGMT", "access_key": "SEC_AK", "privateKey": "SEC_PK", "passphrase": "SEC_PP"}', ("SEC_MGMT", "SEC_AK", "SEC_PK", "SEC_PP")),
            ("HTTP 401 Authorization: Basic dXNlcjpwYXNz", ("dXNlcjpwYXNz",)),
            ("HTTP 401 Authorization: Basic\n  dXNlcjpwYXNz", ("dXNlcjpwYXNz",)),
            ("HTTP 407 Proxy-Authorization: Basic cHJveHk6c2Vj", ("cHJveHk6c2Vj",)),
            ('HTTP 401 Authorization: Digest username="u", response="SEC_DIG"', ("SEC_DIG",)),
            ("Authorization: Bearer x", ("Bearer x",)),
            ("Cookie: sid=SEC_SID; csrf=SEC_CSRF\n  extra=SEC_EXT", ("SEC_SID", "SEC_CSRF", "SEC_EXT")),
            # DeepSeek W4 #1: ANSI-split headers, quoted headers, and truncated/unterminated JSON quotes!
            ("\x1b[1mAuthorization\x1b[0m: Basic \x1b[31mSEC_ANSI1\x1b[0m", ("SEC_ANSI1", "\x1b")),
            ("Authorization: Basic\x1b[0m SEC_ANSI2", ("SEC_ANSI2", "\x1b")),
            ('"Authorization: Basic SEC_QAUTH", "status": 401', ("SEC_QAUTH",)),
            ('"Cookie: sid=SEC_QC1; csrf=SEC_QC2", "status": 401', ("SEC_QC1", "SEC_QC2")),
            ('{"Authorization": "Basic SEC_UNTERM', ("SEC_UNTERM",)),
            # DeepSeek W5 #1: 8-bit C1 CSI/OSC/DCS and newline-split ANSI escapes!
            ("Authorization:\x9b0m Basic SECRET_C1_LEAK", ("SECRET_C1_LEAK", "\x9b", "0m")),
            ("api_key:\x9b0m SECRET_AK_LEAK", ("SECRET_AK_LEAK", "\x9b", "0m")),
            ('{"Authorization":\x9b0m "Basic SECRET_JSON_LEAK"}', ("SECRET_JSON_LEAK", "\x9b")),
            ('{"Authorization":\x9b0m "Basic SECRET_JSON_UNTERM', ("SECRET_JSON_UNTERM", "\x9b")),
            ("Authorization: Basic\x1b[\n0m SECRET_NL_LEAK", ("SECRET_NL_LEAK", "\x1b")),
            ("\x9d0;pwn\x9cAuthorization: Basic SECRET_OSC_LEAK", ("SECRET_OSC_LEAK", "pwn", "\x9d")),
            ("\x90dcs\x9cAuthorization: Basic SECRET_DCS_LEAK", ("SECRET_DCS_LEAK", "dcs", "\x90")),
        ]
        for raw_txt, forbidden_subs in red_cases:
            cleaned = t3v._sanitize_cli_error(raw_txt, max_len=300)
            for sub in forbidden_subs:
                self.assertNotIn(sub, cleaned, f"Secret {sub!r} leaked in {cleaned!r} from {raw_txt!r}")
        # Verify quoted headers preserve trailing fields cleanly!
        self.assertIn('"status": 401', t3v._sanitize_cli_error('"Authorization: Basic SEC_QAUTH", "status": 401', max_len=300))
        self.assertIn('"status": 401', t3v._sanitize_cli_error('"Cookie: sid=SEC_QC1; csrf=SEC_QC2", "status": 401', max_len=300))

        # 2. C1 controls (\x9b CSI) stripped in _sanitize_terminal_text and _sanitize_notify_arg.
        self.assertNotIn("\x9b", t3v._sanitize_terminal_text("\x9b31mRED\x9b0m"))
        self.assertNotIn("\x9b", t3v._sanitize_notify_arg("\x9b31mRED\x9b0m", max_chars=80))

        # 3. check_server omits raw rejected origin completely AND rejects [[::1]] / [127.0.0.1] while accepting [::1].
        with (
            mock.patch.object(t3v, "is_server_running", return_value=True),
            mock.patch.object(t3v.urllib.request, "urlopen", side_effect=AssertionError("must not open")),
        ):
            res_orig = t3v.check_server(
                {"pid": 1, "origin": "HTTP://user:SEC_PASS@127.0.0.1:3773/?k=SEC_TOK", "serverVersion": "0.1.18"},
                "0.1.18",
            )
        self.assertEqual(res_orig.status, "FAIL")
        self.assertNotIn("SEC_PASS", res_orig.summary)
        self.assertNotIn("SEC_TOK", res_orig.summary)
        self.assertNotIn("127.0.0.1:3773", res_orig.summary)

        for bad_host in ("[[::1]]", "[127.0.0.1]", "[localhost]"):
            with (
                mock.patch.object(t3v, "is_server_running", return_value=True),
                mock.patch.object(t3v.urllib.request, "urlopen", side_effect=AssertionError("must not open bad host")),
            ):
                res_bh = t3v.check_server({"pid": 1, "host": bad_host, "port": 3773, "serverVersion": "0.1.18"}, "0.1.18")
            self.assertEqual(res_bh.status, "FAIL", f"Host {bad_host!r} must FAIL")

        opened: list[str] = []

        class _OkResp:
            status = 200
            def __enter__(self) -> Any:
                return self
            def __exit__(self, *a: Any) -> None:
                pass

        with (
            mock.patch.object(t3v, "is_server_running", return_value=True),
            mock.patch.object(t3v.urllib.request, "urlopen", side_effect=lambda req, timeout=5: opened.append(req.full_url) or _OkResp()),
        ):
            res_b6 = t3v.check_server({"pid": 1, "host": "[::1]", "port": 3773, "serverVersion": "0.1.18"}, "0.1.18")
        self.assertEqual(res_b6.status, "PASS")
        self.assertEqual(opened, ["http://[::1]:3773/"])

        # 4. Doctor other_lines, provider messages, check_patches active_sync/targets/infra_results, and check_skills tree_name sanitized!
        db_p = self.userdata / "statev2.sqlite"
        con = t3v.sqlite3.connect(str(db_p))
        try:
            con.execute("CREATE TABLE projection_projects (project_id TEXT, deleted_at TEXT)")
            con.execute("INSERT INTO projection_projects VALUES ('-x', NULL)")
            con.commit()
        finally:
            con.close()

        t3v._DOCTOR_RUN_CACHE.clear()
        with (
            mock.patch.object(t3v, "HOME", self.fake_home),
            mock.patch.object(t3v, "T3_HOME", self.t3_home),
            mock.patch.object(t3v, "USERDATA", self.userdata),
            mock.patch.object(t3v, "OPENCODE_DB", self.root / "no-oc.db"),
            mock.patch.object(t3v, "run_cmd", return_value=(1, "", "\x1b[31m\x9b31mHTTP://u:SEC_DOC@h/?k=SEC_Q Authorization: Basic SEC_B")),
        ):
            res_db_san = t3v.check_database(server_alive=False)
        self.assertEqual(res_db_san.status, "FAIL")
        joined_db = res_db_san.summary + "\n".join(res_db_san.details)
        for bad in ("\x1b", "\x9b", "SEC_DOC", "SEC_Q", "SEC_B"):
            self.assertNotIn(bad, joined_db)

        # CLI `-x` project ID: `--project=-x` in check_database AND `--` before `-x` in run_live_probes!
        t3v._DOCTOR_RUN_CACHE.clear()
        cli_cmds: list[list[str]] = []

        def _cap_cli(cmd: list[str], timeout: float = 20.0) -> tuple[int, str, str]:
            cli_cmds.append(cmd)
            if "doctor" in cmd:
                return (0, "OK", "")
            if "list" in cmd:
                return (0, "[]", "")
            return (0, json.dumps({"status": "completed", "reply": "T3_AG_OK"}), "")

        (self.caches / "antigravity.json").write_text(
            json.dumps(self._valid_cache("antigravity", checked_at="2026-12-22T09:00:15Z")),
            encoding="utf-8",
        )
        with (
            mock.patch.object(t3v, "HOME", self.fake_home),
            mock.patch.object(t3v, "T3_HOME", self.t3_home),
            mock.patch.object(t3v, "USERDATA", self.userdata),
            mock.patch.object(t3v, "CACHES", self.caches),
            mock.patch.object(t3v, "OPENCODE_DB", self.root / "no-oc.db"),
            mock.patch.object(t3v, "run_cmd", side_effect=_cap_cli),
        ):
            self.assertEqual(t3v.check_database(server_alive=True).status, "PASS")
            self.assertEqual(t3v.run_live_probes().status, "WARN")
        tl_cmd = next(c for c in cli_cmds if "list" in c)
        ts_cmd = next(c for c in cli_cmds if "start" in c)
        self.assertIn("--project=-x", tl_cmd)
        self.assertNotIn("--project", tl_cmd)
        dd_idx = ts_cmd.index("--")
        self.assertEqual(ts_cmd[dd_idx + 1], "-x")

        # check_patches ANSI/C1 & cap on active_sync.service, pending targets, infra_results; check_skills tree_name ANSI stripping!
        patches_bin = self.local_bin / "t3-patches"
        patches_bin.write_text("#!/bin/sh\n", encoding="utf-8")
        dirty_patch_payload = {
            "patches": [{"id": "p1", "enabled": True, "applied": False}],
            "active_sync": {"pid": 77, "service": "\x1b[31m\x9b31m" + ("S" * 200)},
            "pending_autofix_request": {"target_kind": "patch", "targets": ["\x1b[31mT1"]},
            "latest_autofix_report": {"overall_status": "failed", "target_version": "1.0", "infra_results": ["\x1b[31mIR1"]},
        }
        with (
            mock.patch.object(t3v, "HOME", self.fake_home),
            mock.patch.object(t3v, "is_patches_lock_held", return_value=False),
            mock.patch.object(t3v, "is_autofix_lock_held", return_value=False),
        ):
            res_psan = t3v.check_patches(patches_status=(0, dirty_patch_payload, ""), runtime=None)
        joined_psan = res_psan.summary + "\n".join(res_psan.details)
        self.assertNotIn("\x1b", joined_psan)
        self.assertNotIn("\x9b", joined_psan)
        self.assertNotIn("S" * 100, joined_psan)

        fake_cur = self.root / "skill_curator.py"
        fake_cur.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
        for bad_tree_json in (
            json.dumps({"hermes_user_count": 1, "\x1b[31mBAD\x9b0m": {"count": "no", "missing_from_hermes": [], "content_drift_vs_hermes": [], "oversized_gt_24kb": []}}),
            json.dumps({"hermes_user_count": 1, "\x1b[31mBAD\x9b0m": {"count": 1, "extra_local": "no", "missing_from_hermes": [], "content_drift_vs_hermes": [], "oversized_gt_24kb": []}}),
            json.dumps({"hermes_user_count": 1, "\x1b[31mBAD\x9b0m": {"count": 1, "missing_from_hermes": "no", "content_drift_vs_hermes": [], "oversized_gt_24kb": []}}),
        ):
            with mock.patch.object(t3v, "SKILL_CURATOR", fake_cur), mock.patch.object(t3v, "run_cmd", return_value=(0, bad_tree_json, "")):
                res_sk = t3v.check_skills()
            self.assertEqual(res_sk.status, "WARN")
            self.assertNotIn("\x1b", res_sk.summary)
            self.assertNotIn("\x9b", res_sk.summary)
        # DeepSeek W4 #1 + W5 #1: check_skills rc!=0 and rc==124 stderr/stdout lines MUST strip 7-bit & 8-bit C1 ANSI and redact secrets!
        for sk_rc in (1, 124):
            with mock.patch.object(t3v, "SKILL_CURATOR", fake_cur), mock.patch.object(
                t3v,
                "run_cmd",
                return_value=(
                    sk_rc,
                    "",
                    "\x1b[1mAuthorization\x1b[0m: Basic \x1b[31mSEC_SK\x1b[0m\n"
                    "Authorization:\x9b0m Basic SECRET_SKILLS_LEAK\n"
                    "HTTP://u:SEC_SK2@h/?k=SEC_SK3",
                ),
            ):
                res_sk_err = t3v.check_skills()
            self.assertEqual(res_sk_err.status, "WARN")
            joined_sk = "\n".join(res_sk_err.details)
            for bad in ("\x1b", "\x9b", "SEC_SK", "SECRET_SKILLS_LEAK", "SEC_SK2", "SEC_SK3"):
                self.assertNotIn(bad, joined_sk, f"check_skills rc={sk_rc} leaked {bad!r} in {joined_sk!r}")

    def test_round7_opencode_correlation_stalls_whatwg_iso_patches_main_and_doctor_cache(self) -> None:
        started_at = datetime(2026, 12, 22, 9, 0, 0, tzinfo=timezone.utc)
        now_utc = started_at + timedelta(seconds=60)
        cutoff_ns = int(started_at.timestamp() * 1_000_000_000)
        rt = {"pid": 123, "startedAt": started_at.isoformat().replace("+00:00", "Z"), "serverVersion": "0.1.18"}

        class _FrozenDT(datetime):
            @classmethod
            def now(cls, tz: Any = None) -> datetime:
                return now_utc if tz is not None else now_utc.replace(tzinfo=None)

        def _ns(off: float) -> int:
            return cutoff_ns + int(off * 1_000_000_000)

        def _run_tr(lines: list[str]) -> t3v.CheckResult:
            for p in list(self.logs.glob("*")):
                p.unlink()
            (self.logs / "server.trace.ndjson").write_text("\n".join(lines) + "\n", encoding="utf-8")
            with (
                mock.patch.object(t3v, "HOME", self.fake_home),
                mock.patch.object(t3v, "T3_HOME", self.t3_home),
                mock.patch.object(t3v, "USERDATA", self.userdata),
                mock.patch.object(t3v, "LOGS", self.logs),
                mock.patch.object(t3v, "CACHES", self.caches),
                mock.patch.object(t3v, "datetime", _FrozenDT),
                mock.patch.object(t3v, "read_runtime_probe_env", return_value=({}, "server_proc")),
            ):
                return t3v.check_traces(rt, applied_patches=set())

        # 1. OpenCode contradictory evidence: status_code=500, POST, url.full port/path mismatch, future 200, paired 401 wrong instance/method/code, port mismatch -> WARN;
        #    default-port remote spans (server.address without server.port) -> PASS!
        ok_200 = _make_span(
            "GET",
            tag="Success",
            trace_id="r1",
            span_id="rs1",
            end_ns=_ns(30.0),
            duration_ms=50.0,
            attributes={
                "http.request.method": "GET",
                "url.path": "/api/experimental/usage/limits",
                "url.full": "http://127.0.0.1:44444/api/experimental/usage/limits",
                "server.address": "127.0.0.1",
                "server.port": 44444,
                "http.response.status_code": 200,
            },
        )
        for bad_to_attrs in (
            {"http.request.method": "GET", "url.path": "/api/experimental/usage/limits", "http.response.status_code": 500, "server.address": "127.0.0.1", "server.port": 44444},
            {"http.request.method": "POST", "url.path": "/api/experimental/usage/limits", "server.address": "127.0.0.1", "server.port": 44444},
            {"http.request.method": "GET", "url.path": "/api/experimental/usage/limits", "url.full": "http://127.0.0.1:55555/api/experimental/usage/limits", "server.address": "127.0.0.1", "server.port": 44444},
            {"http.request.method": "GET", "url.path": "/api/experimental/usage/limits", "url.full": "http://127.0.0.1:44444/api/other", "server.address": "127.0.0.1", "server.port": 44444},
            {"http.request.method": "GET", "url.path": "/api/experimental/usage/limits", "server.address": "127.0.0.1", "server.port": 55555},
        ):
            to_sp = _make_span(
                "GET",
                tag="Interrupted",
                cause=f"{t3v.WS_SUBSCRIBE_INTERRUPT_MARKER}\n  at OpenCode2Client.usageLimits",
                trace_id="t1",
                span_id="s1",
                end_ns=_ns(20.0),
                duration_ms=5000.0,
                attributes=bad_to_attrs,
            )
            self.assertEqual(_run_tr([to_sp, ok_200]).status, "WARN", f"Contradictory timeout attrs must WARN: {bad_to_attrs!r}")

        good_to = _make_span(
            "GET",
            tag="Interrupted",
            cause=f"{t3v.WS_SUBSCRIBE_INTERRUPT_MARKER}\n  at OpenCode2Client.usageLimits",
            trace_id="t2",
            span_id="s2",
            end_ns=_ns(20.0),
            duration_ms=5000.0,
            attributes={"http.request.method": "GET", "url.path": "/api/experimental/usage/limits", "server.address": "127.0.0.1", "server.port": 44444, "providerInstanceId": "opencode"},
        )
        # Future HTTP-200 (+1h) and POST HTTP-200 MUST NOT suppress!
        fut_200 = _make_span(
            "GET", tag="Success", trace_id="rf", span_id="rsf", end_ns=_ns(3660.0), duration_ms=50.0,
            attributes={"http.request.method": "GET", "url.path": "/api/experimental/usage/limits", "server.address": "127.0.0.1", "server.port": 44444, "providerInstanceId": "opencode", "http.response.status_code": 200},
        )
        post_200 = _make_span(
            "GET", tag="Success", trace_id="rp", span_id="rsp", end_ns=_ns(30.0), duration_ms=50.0,
            attributes={"http.request.method": "POST", "url.path": "/api/experimental/usage/limits", "server.address": "127.0.0.1", "server.port": 44444, "providerInstanceId": "opencode", "http.response.status_code": 200},
        )
        self.assertEqual(_run_tr([good_to, fut_200]).status, "WARN")
        self.assertEqual(_run_tr([good_to, post_200]).status, "WARN")

        # Paired 401 fallback with wrong providerInstanceId / POST / status 500 MUST WARN!
        ok_200_oc = _make_span(
            "GET", tag="Success", trace_id="r2", span_id="rs2", end_ns=_ns(30.0), duration_ms=50.0,
            attributes={"http.request.method": "GET", "url.path": "/api/experimental/usage/limits", "server.address": "127.0.0.1", "server.port": 44444, "providerInstanceId": "opencode", "http.response.status_code": 200},
        )
        for bad_401_attrs in (
            {"providerInstanceId": "other"},
            {"providerInstanceId": 123},
            {"providerInstanceId": "opencode", "http.request.method": "POST", "http.response.status_code": 401},
            {"providerInstanceId": "opencode", "http.request.method": "GET", "http.response.status_code": 500},
        ):
            f401 = _make_span(
                "GET",
                tag="Failure",
                cause="HttpClientError: StatusCode error (401 GET https://opencode.ai/zen/go/v1/usage)",
                trace_id="t2",
                span_id="s401",
                end_ns=_ns(22.0),
                duration_ms=200.0,
                attributes=bad_401_attrs,
            )
            self.assertEqual(_run_tr([good_to, f401, ok_200_oc]).status, "WARN", f"Bad paired 401 attrs must WARN: {bad_401_attrs!r}")

        # Default-port remote OpenCode spans:
        # (a) Both omit server.port & url.full -> both map to ("remote.example", None) -> PASS!
        rem_to = _make_span(
            "GET", tag="Interrupted", cause=f"{t3v.WS_SUBSCRIBE_INTERRUPT_MARKER}\n  at OpenCode2Client.usageLimits",
            trace_id="rt1", span_id="rs1", end_ns=_ns(20.0), duration_ms=5000.0,
            attributes={"http.request.method": "GET", "url.path": "/api/experimental/usage/limits", "server.address": "remote.example"},
        )
        rem_200 = _make_span(
            "GET", tag="Success", trace_id="rt2", span_id="rs2", end_ns=_ns(30.0), duration_ms=50.0,
            attributes={"http.request.method": "GET", "url.path": "/api/experimental/usage/limits", "server.address": "remote.example", "http.response.status_code": 200},
        )
        self.assertEqual(_run_tr([rem_to, rem_200]).status, "PASS")
        # (b) url.full implicit HTTPS (port 443) matches explicit server.port=443 -> PASS;
        #     url.full implicit HTTP (port 80) MUST NOT match implicit HTTPS (port 443) -> WARN!
        rem_https_to = _make_span(
            "GET", tag="Interrupted", cause=f"{t3v.WS_SUBSCRIBE_INTERRUPT_MARKER}\n  at OpenCode2Client.usageLimits",
            trace_id="rt3", span_id="rs3", end_ns=_ns(20.0), duration_ms=5000.0,
            attributes={"http.request.method": "GET", "url.path": "/api/experimental/usage/limits", "url.full": "https://remote.example/api/experimental/usage/limits", "server.address": "remote.example"},
        )
        rem_443_200 = _make_span(
            "GET", tag="Success", trace_id="rt4", span_id="rs4", end_ns=_ns(30.0), duration_ms=50.0,
            attributes={"http.request.method": "GET", "url.path": "/api/experimental/usage/limits", "server.address": "remote.example", "server.port": 443, "http.response.status_code": 200},
        )
        rem_http_200 = _make_span(
            "GET", tag="Success", trace_id="rt5", span_id="rs5", end_ns=_ns(30.0), duration_ms=50.0,
            attributes={"http.request.method": "GET", "url.path": "/api/experimental/usage/limits", "url.full": "http://remote.example/api/experimental/usage/limits", "server.address": "remote.example", "http.response.status_code": 200},
        )
        self.assertEqual(_run_tr([rem_https_to, rem_443_200]).status, "PASS")
        self.assertEqual(_run_tr([rem_https_to, rem_http_200]).status, "WARN")

        # 2. Fast-path (:5066) AND auth-rescan (:5638) _min_plausible_trace_ns (endTimeUnixNano: 0) MUST fail closed!
        #    Compact JSON (separators=(",",":")) specifically exercises the fast-path regex branch.
        zero_fast_compact = json.dumps(
            {
                "type": "effect-span",
                "name": "ok.span",
                "traceId": "zf",
                "spanId": "zs",
                "startTimeUnixNano": "0",
                "endTimeUnixNano": "0",
                "durationMs": 10.0,
                "exit": {"_tag": "Success"},
            },
            separators=(",", ":"),
        )
        auth_499 = _make_span(
            "GET", tag="Interrupted", cause=t3v.WS_SUBSCRIBE_INTERRUPT_MARKER,
            trace_id="auth-z", span_id="a1", end_ns=_ns(5.0), duration_ms=1000.0,
            attributes={"http.request.method": "GET", "url.path": "/api/auth/session", "http.response.status_code": 499},
        )
        auth_ok = _make_span(
            "environment.auth.session", tag="Success", trace_id="auth-z", span_id="a2",
            end_ns=_ns(8.0), duration_ms=1000.0,
        )
        # Positive control: clean [auth_499, auth_ok] suppresses cleanly -> PASS!
        self.assertEqual(_run_tr([auth_499, auth_ok]).status, "PASS")
        # Fast-path mutant killer: compact zero-timestamp Success span latches corrupt and blocks auth-499 suppression -> WARN!
        res_zf = _run_tr([zero_fast_compact, auth_499, auth_ok])
        self.assertEqual(res_zf.status, "WARN", f"Fast-path endTimeUnixNano=0 must block suppression -> WARN: {res_zf}")
        self.assertTrue(any("skipped 1 corrupt/malformed line(s)" in d for d in res_zf.details))

        # Auth-rescan mutant killer: pass 1 sees clean [auth_499, auth_ok] (so auth-rescan runs);
        # pass 2 (auth-rescan) sees zero-timestamp span -> hits line :5638 -> blocks suppression -> WARN!
        for p in list(self.logs.glob("*")):
            p.unlink()
        trace_p = self.logs / "server.trace.ndjson"
        trace_p.write_text("\n".join([auth_499, auth_ok]) + "\n", encoding="utf-8")
        rescan_p = self.logs / "rescan_zero.ndjson"
        rescan_p.write_text("\n".join([zero_fast_compact, auth_499, auth_ok]) + "\n", encoding="utf-8")
        open_calls = {"n": 0}

        @contextlib.contextmanager
        def _fake_open_traces(log_name: str, _started: Any) -> Any:
            if log_name != "server.trace.ndjson":
                yield []
                return
            open_calls["n"] += 1
            chosen_p = trace_p if open_calls["n"] == 1 else rescan_p
            with chosen_p.open("r", encoding="utf-8") as fh:
                yield [(chosen_p, fh)]

        with (
            mock.patch.object(t3v, "HOME", self.fake_home),
            mock.patch.object(t3v, "T3_HOME", self.t3_home),
            mock.patch.object(t3v, "USERDATA", self.userdata),
            mock.patch.object(t3v, "LOGS", self.logs),
            mock.patch.object(t3v, "CACHES", self.caches),
            mock.patch.object(t3v, "datetime", _FrozenDT),
            mock.patch.object(t3v, "read_runtime_probe_env", return_value=({}, "server_proc")),
            mock.patch.object(t3v, "_open_trace_files_for_session", side_effect=_fake_open_traces),
        ):
            res_auth_z = t3v.check_traces(rt, applied_patches=set())
        self.assertGreaterEqual(open_calls["n"], 2, "Auth-rescan pass must have executed")
        self.assertEqual(res_auth_z.status, "WARN", f"Auth-rescan endTimeUnixNano=0 must block suppression -> WARN: {res_auth_z}")

        # 3. Multi-segment NUL stalls retain ALL segments, never drop 6000ms, never reset uncertain_lines, and append discarded fragment note!
        t_in = (started_at + timedelta(seconds=20)).isoformat().replace("+00:00", "Z")
        t_pre = (started_at - timedelta(seconds=20)).isoformat().replace("+00:00", "Z")
        (self.logs / "event-loop-stalls.ndjson").write_text(
            f'{{"time":"{t_in}","delayMaxMs":6000}}\x00\x00{{"time":"{t_in}","delayMaxMs":200}}\n',
            encoding="utf-8",
        )
        with mock.patch.object(t3v, "LOGS", self.logs):
            c1, d1, _, _, u1 = t3v._check_event_loop_stalls_since(started_at)
        self.assertEqual((c1, d1), (2, 6000))
        self.assertGreaterEqual(u1, 1)

        (self.logs / "event-loop-stalls.ndjson").write_text(
            f'{{"time":"{t_in}","delayMaxMs":6000}}\x00\x00{{"time":"{t_pre}","delayMaxMs":200}}\n',
            encoding="utf-8",
        )
        with mock.patch.object(t3v, "LOGS", self.logs):
            c2, d2, _, _, u2 = t3v._check_event_loop_stalls_since(started_at)
        self.assertEqual((c2, d2), (1, 6000))
        self.assertGreaterEqual(u2, 1)

        st_notes: list[str] = []
        (self.logs / "event-loop-stalls.ndjson").write_text(
            f'broken-frag\x00\x00{{"time":"{t_in}","delayMaxMs":200}}\n',
            encoding="utf-8",
        )
        with mock.patch.object(t3v, "LOGS", self.logs):
            c3, _, _, _, u3 = t3v._check_event_loop_stalls_since(started_at, notes=st_notes)
        self.assertEqual(c3, 1)
        self.assertGreaterEqual(u3, 1)
        self.assertTrue(any(n.endswith(", discarded 1 non-empty pre-NUL fragment(s)") for n in st_notes), f"Got: {st_notes}")

        # 4. WHATWG textGenerators.baseUrl + leading-Mark / Unicode 17.0 parity + ISO offset minutes!
        for ok_url in (
            "http://%61.com/v1",
            "\x01http://example.com/v1\x01",
            "http://.\u00e9/v1",
            "http://\u00e9..com/v1",
            "http://\u3002/v1",
            "https://.c&;&\u00e9",
            "http://%ef%bb%bfa.com/v1",
            "http://x\u05c8x.com/v1",
            "http://x\u0e33x.com/v1",
            "http://\u088f\u05d0.com/v1",
        ):
            self.assertTrue(t3v._is_valid_text_generator_base_url(ok_url), f"Expected valid WHATWG URL: {ok_url!r}")
        for bad_url in (
            "http://example.com%/v1",
            "http://a%b/v1",
            "http://ex%zz.com/v1",
            "http://a%2/v1",
            "http://example.com%25/v1",
            "http://example.com%2520/v1",
            "http://%ff.com/v1",
            "http://%c0%af.com/v1",
            "http://%ef%bb%bf/v1",
            "http://a\u200db.com/v1",
            "http://\u0378.com/v1",
            "http://a\u2024b.com/v1",
            "http://a\ufdd0b.com/v1",
            "http://\u05d0a.com/v1",
            "http://xn--invalid---.\u00e9/v1",
            "http://\u0900x.com/v1",
            "http://\u05c8x.com/v1",
            "http://\u20ddx.com/v1",
            "http://\u0e33x.com/v1",
            "http://\u088fx.com/v1",
            # DeepSeek W5 #2: Balinese Unicode 17.0 Bidi_Class L marks rejected in RTL labels!
            "http://\u05d0\u1b3a.com/v1",
            "http://\u05d0\u1b3c.com/v1",
            "http://\u05d0\u1b42.com/v1",
        ):
            self.assertFalse(t3v._is_valid_text_generator_base_url(bad_url), f"Expected invalid WHATWG URL: {bad_url!r}")
        # Verify check_settings offline fallback (doc_verdict == "unknown") rejects all 4 leading-Mark URLs & accepts interior!
        for url_cand, exp_st in (
            ("http://\u0900x.com/v1", "FAIL"),
            ("http://\u05c8x.com/v1", "FAIL"),
            ("http://\u20ddx.com/v1", "FAIL"),
            ("http://\u0e33x.com/v1", "FAIL"),
            ("http://x\u0e33x.com/v1", "PASS"),
        ):
            (self.userdata / "settings.json").write_text(
                json.dumps({"textGenerators": {"g1": {"kind": "anthropic", "baseUrl": url_cand}}}),
                encoding="utf-8",
            )
            with (
                mock.patch.object(t3v, "HOME", self.fake_home),
                mock.patch.object(t3v, "T3_HOME", self.t3_home),
                mock.patch.object(t3v, "USERDATA", self.userdata),
                mock.patch.object(t3v, "_get_doctor_settings_verdict", return_value=("unknown", "")),
            ):
                res_set = t3v.check_settings()
            self.assertEqual(res_set.status, exp_st, f"check_settings offline for {url_cand!r} -> {res_set}")

        for bad_iso in ("2026-12-22T09:00:00+00:60", "2026-12-22T09:00:00+00:99", "2026-12-22T09:00:00+24:00", "2026-12-22T09:00:00+0060"):
            self.assertIsNone(t3v.parse_iso_utc(bad_iso), f"Must reject ISO offset {bad_iso!r}")
        for ok_iso in ("2026-12-22T09:00:00+23:59", "2026-12-22T09:00:00-0500", "2026-12-22T09:00:00+05:30"):
            self.assertIsNotNone(t3v.parse_iso_utc(ok_iso), f"Must accept ISO offset {ok_iso!r}")

        # 5. Patch duplicate IDs + missing version keys + 0-enabled stale version!
        dup_conflict = {
            "patches": [
                {"id": "p1", "enabled": True, "applied": True},
                {"id": "p1", "enabled": True, "applied": False},
            ]
        }
        self.assertEqual(t3v.extract_applied_patch_ids(dup_conflict), set())
        self.assertEqual(
            t3v.extract_applied_patch_ids({
                "patches": [
                    {"id": "p1", "enabled": True, "applied": True},
                    {"id": " p1 ", "enabled": True, "applied": True},
                    {"id": "p2", "enabled": True, "applied": True},
                ]
            }),
            {"p2"},
        )
        patches_bin = self.local_bin / "t3-patches"
        patches_bin.write_text("#!/bin/sh\n", encoding="utf-8")
        for p_payload, p_kw, exp_frag in (
            ({"package": "0.1.18_nightly.20261222.6600-1", "upstream_version": "0.1.18-nightly.20261222.6600", "patches": []}, {"expected_raw_ver": "0.1.18_nightly.20261222.6614-2", "expected_pkg_ver": "0.1.18-nightly.20261222.6614"}, "stale t3-patches status version"),
            ({"upstream_version": "0.1.18-nightly.20261222.6614", "patches": [{"id": "p1", "enabled": True, "applied": True}]}, {"expected_raw_ver": "0.1.18_nightly.20261222.6614-2", "expected_pkg_ver": "0.1.18-nightly.20261222.6614"}, "stale t3-patches status version"),
            ({"package": "0.1.18_nightly.20261222.6614-2", "patches": [{"id": "p1", "enabled": True, "applied": True}]}, {"expected_raw_ver": "0.1.18_nightly.20261222.6614-2", "expected_pkg_ver": "0.1.18-nightly.20261222.6614"}, "stale t3-patches status version"),
            ({"patches": [{"id": "p1", "enabled": True, "applied": True}, {"id": "p1", "enabled": True, "applied": True}]}, {}, "malformed patch entry"),
        ):
            with (
                mock.patch.object(t3v, "HOME", self.fake_home),
                mock.patch.object(t3v, "is_patches_lock_held", return_value=False),
                mock.patch.object(t3v, "is_autofix_lock_held", return_value=False),
            ):
                res_cp = t3v.check_patches(patches_status=(0, p_payload, ""), runtime=None, **p_kw)
            self.assertEqual(res_cp.status, "WARN", f"Expected WARN for {p_payload!r}: {res_cp}")
            self.assertIn(exp_frag, res_cp.summary)

        # 6. main() individual version-pinning kwargs (expected_raw_ver & expected_pkg_ver separately!) + --on-update doctor cache clear!
        for stale_field, stale_val in (
            ("package", "0.1.18_nightly.20261222.6600-1"),
            ("upstream_version", "0.1.18-nightly.20261222.6600"),
        ):
            st_payload = {
                "package": "0.1.18_nightly.20261222.6614-2",
                "upstream_version": "0.1.18-nightly.20261222.6614",
                "patches": [{"id": "pr-50251", "enabled": True, "applied": True}],
            }
            st_payload[stale_field] = stale_val
            seen_ap: dict[str, Any] = {}
            rt_m = {"pid": 1, "startedAt": "2026-12-22T09:00:00Z", "serverVersion": "0.1.18-nightly.20261222.6614"}
            st_dir = self.root / f"st-{stale_field}"
            st_dir.mkdir()
            # Pre-seed _DOCTOR_RUN_CACHE to prove --on-update clears it after maybe_wait_for_startup!
            t3v._DOCTOR_RUN_CACHE[("sentinel", "", "", None, None, 0)] = (None, (0, None, []))
            patches_m = [
                mock.patch.object(sys, "argv", ["t3-verify", "--on-update", "--wait-startup", "1"]),
                mock.patch.object(sys, "stdout", io.StringIO()),
                mock.patch.object(sys, "stderr", io.StringIO()),
                mock.patch.object(t3v, "HOME", self.fake_home),
                mock.patch.object(t3v, "T3_HOME", self.t3_home),
                mock.patch.object(t3v, "USERDATA", self.userdata),
                mock.patch.object(t3v, "STATE_DIR", st_dir),
                mock.patch.object(t3v, "LOCK_FILE", st_dir / "run.lock"),
                mock.patch.object(t3v, "PACMAN_DB_LOCK", self.root / "no-pac.lck"),
                mock.patch.object(t3v, "LAST_CHECKED_FILE", st_dir / "lc.json"),
                mock.patch.object(t3v, "LAST_REPORT_TXT", st_dir / "lr.txt"),
                mock.patch.object(t3v, "LAST_REPORT_JSON", st_dir / "lr.json"),
                mock.patch.object(t3v, "get_installed_packages", return_value={"t3code-nightly-bin": "0.1.18_nightly.20261222.6614-2"}),
                mock.patch.object(t3v, "get_server_runtime", return_value=rt_m),
                mock.patch.object(t3v, "maybe_wait_for_startup", return_value=rt_m),
                mock.patch.object(t3v, "is_server_running", return_value=True),
                mock.patch.object(t3v, "is_server_predating_package", return_value=False),
                mock.patch.object(t3v, "is_patches_lock_held", return_value=False),
                mock.patch.object(t3v, "run_cmd", return_value=(0, "", "")),
                mock.patch.object(t3v, "fetch_patches_status", return_value=(0, st_payload, "")),
                mock.patch.object(t3v, "check_package", return_value=(t3v.CheckResult("package", "PASS", "ok"), "t3code-nightly-bin", "0.1.18-nightly.20261222.6614")),
                mock.patch.object(t3v, "check_cli", return_value=t3v.CheckResult("cli", "PASS", "ok")),
                mock.patch.object(t3v, "check_server", return_value=t3v.CheckResult("server", "PASS", "ok")),
                mock.patch.object(t3v, "check_database", return_value=t3v.CheckResult("database", "PASS", "ok")),
                mock.patch.object(t3v, "check_settings", return_value=t3v.CheckResult("settings", "PASS", "ok")),
                mock.patch.object(t3v, "check_providers", side_effect=lambda r, server_alive=True, applied_patches=None: seen_ap.__setitem__("prov", applied_patches) or t3v.CheckResult("providers", "PASS", "ok")),
                mock.patch.object(t3v, "check_traces", side_effect=lambda r, server_alive=True, server_healthy=True, applied_patches=None: seen_ap.__setitem__("tr", applied_patches) or t3v.CheckResult("traces", "PASS", "ok")),
                mock.patch.object(t3v, "check_integrations", return_value=t3v.CheckResult("integrations", "PASS", "ok")),
                mock.patch.object(t3v, "check_skills", return_value=t3v.CheckResult("skills", "PASS", "ok")),
                mock.patch.object(t3v, "check_patches", return_value=t3v.CheckResult("patches", "PASS", "ok")),
                mock.patch.object(t3v, "send_notification"),
            ]
            with contextlib.ExitStack() as stack:
                for pm in patches_m:
                    stack.enter_context(pm)
                rc_m = t3v.main()
            self.assertEqual(rc_m, 0)
            self.assertIsNone(seen_ap["prov"], f"Stale {stale_field} must pin applied_patches=None in main()")
            self.assertIsNone(seen_ap["tr"], f"Stale {stale_field} must pin applied_patches=None in main()")
            self.assertNotIn(("sentinel", "", "", None, None, 0), t3v._DOCTOR_RUN_CACHE)


if __name__ == "__main__":
    unittest.main()
