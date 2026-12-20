#!/usr/bin/env python3
"""Unit tests for /home/frontstreet/.local/bin/t3-verify."""

from __future__ import annotations

import errno
import importlib.machinery
import importlib.util
import io
import json
import os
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
                # (c) Mid-session (+1215s) child under OpenCodeRuntime.loadOpenCode2Catalog with no-query URL
                _make_span("GET /api/model/default", tag="Interrupted", cause=clean_cause, trace_id="tid-oc-2", span_id="md-3", parent_span_id="cat-2", end_ns=self._ns(1215.452), duration_ms=1000.7, attributes={"url.full": "http://127.0.0.1:36599/api/model/default", "server.address": "127.0.0.1", "server.port": 36599}),
                _make_span("OpenCodeRuntime.loadOpenCode2Catalog", tag="Success", trace_id="tid-oc-2", span_id="cat-2", end_ns=self._ns(1221.369), duration_ms=6917.4),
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


class TestCheckProviders(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.caches_dir = Path(self._tmp.name) / "caches"
        self.caches_dir.mkdir(parents=True)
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
                "status": "ready",
                "auth": {"status": "authenticated"},
                "version": "1.0.0",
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
                        "windows": [{"label": "5h", "usedPercent": 10}],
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
    ) -> Any:
        fake_now = self.started_at + timedelta(seconds=now_offset_s)

        class _FrozenDateTime(datetime):
            @classmethod
            def now(cls, tz: Any = None) -> datetime:
                return fake_now if tz is not None else fake_now.replace(tzinfo=None)

        with (
            mock.patch.object(t3v, "CACHES", self.caches_dir),
            mock.patch.object(t3v, "datetime", _FrozenDateTime),
            mock.patch.object(
                t3v, "read_runtime_probe_env", return_value=(runtime_env or {}, "server_proc")
            ),
            mock.patch.dict(os.environ, {}, clear=False),
        ):
            for key in t3v.PROVIDER_PROBE_ENV_KEYS.values():
                os.environ.pop(key, None)
            return t3v.check_providers(
                self.runtime, server_alive=True, applied_patches=applied_patches
            )

    def test_opencode_cold_usage_window_headroom_boundaries(self) -> None:
        # 1. Unpatched OpenCode (applied_patches=set(), probe_timeout_s=15s -> cold_usage_window_s=60s):
        #    Live unpatched cold boot (~36s server start + 5s probe -> +42.2s) degrades to WARN, not FAIL.
        self._write_caches(target_provider="opencode", checked_offset_s=42.2)
        res_boot = self._run_check_providers(
            now_offset_s=125.0,
            applied_patches=set(),
            runtime_env={"T3CODE_OPENCODE_PROBE_TIMEOUT_MS": "60000"},
        )
        self.assertEqual(res_boot.status, "WARN", f"Expected cold-start WARN at +42.2s, got {res_boot}")
        self.assertTrue(
            any("opencode: cold-start usage probe timed out at boot" in d for d in res_boot.details)
        )

        # Exact 60.0s boundary (with 60000ms env override present) -> still cold-start WARN.
        self._write_caches(target_provider="opencode", checked_offset_s=60.0)
        res_edge = self._run_check_providers(
            now_offset_s=125.0,
            applied_patches=set(),
            runtime_env={"T3CODE_OPENCODE_PROBE_TIMEOUT_MS": "60000"},
        )
        self.assertEqual(res_edge.status, "WARN", f"Expected WARN at exact 60.0s boundary, got {res_edge}")

        # Outside 60s boot window (+60.5s) even WITH T3CODE_OPENCODE_PROBE_TIMEOUT_MS=60000 -> FAIL cleanly.
        self._write_caches(target_provider="opencode", checked_offset_s=60.5)
        res_past = self._run_check_providers(
            now_offset_s=125.0,
            applied_patches=set(),
            runtime_env={"T3CODE_OPENCODE_PROBE_TIMEOUT_MS": "60000"},
        )
        self.assertEqual(res_past.status, "FAIL", f"Expected FAIL past 60s window, got {res_past}")
        self.assertTrue(any("opencode: usageLimits unavailable (probeFailed:" in d for d in res_past.details))

        # Unknown patch state (applied_patches=None) with T3CODE_OPENCODE_PROBE_TIMEOUT_MS=60000
        # MUST fail closed to the unpatched 60s window (not widen to 80s): +60s WARN, +70s FAIL.
        self._write_caches(target_provider="opencode", checked_offset_s=60.0)
        res_unknown_edge = self._run_check_providers(
            now_offset_s=125.0,
            applied_patches=None,
            runtime_env={"T3CODE_OPENCODE_PROBE_TIMEOUT_MS": "60000"},
        )
        self.assertEqual(res_unknown_edge.status, "WARN", f"Expected WARN at +60s when applied_patches=None, got {res_unknown_edge}")

        self._write_caches(target_provider="opencode", checked_offset_s=70.0)
        res_unknown_fail = self._run_check_providers(
            now_offset_s=125.0,
            applied_patches=None,
            runtime_env={"T3CODE_OPENCODE_PROBE_TIMEOUT_MS": "60000"},
        )
        self.assertEqual(res_unknown_fail.status, "FAIL", f"Expected FAIL at +70s when applied_patches=None, got {res_unknown_fail}")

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

        # Non-probeFailed reason inside 60s window -> FAIL cleanly.
        self._write_caches(target_provider="opencode", checked_offset_s=42.2, reason="unauthorized")
        res_auth = self._run_check_providers(now_offset_s=125.0, applied_patches=set())
        self.assertEqual(res_auth.status, "FAIL", f"Expected FAIL for non-probeFailed reason, got {res_auth}")

        # 2. Patched OpenCode with T3CODE_OPENCODE_PROBE_TIMEOUT_MS=60000 -> window = max(60, 60+20) = 80s
        #    for both local-opencode-cold-start and legacy local-cold-start-probes patch IDs.
        for patch_id in ("local-opencode-cold-start", "local-cold-start-probes"):
            self._write_caches(target_provider="opencode", checked_offset_s=75.0)
            res_patched_ok = self._run_check_providers(
                now_offset_s=125.0,
                applied_patches={patch_id},
                runtime_env={"T3CODE_OPENCODE_PROBE_TIMEOUT_MS": "60000"},
            )
            self.assertEqual(res_patched_ok.status, "WARN", f"Expected WARN at +75s patched ({patch_id}), got {res_patched_ok}")

            self._write_caches(target_provider="opencode", checked_offset_s=80.5)
            res_patched_fail = self._run_check_providers(
                now_offset_s=125.0,
                applied_patches={patch_id},
                runtime_env={"T3CODE_OPENCODE_PROBE_TIMEOUT_MS": "60000"},
            )
            self.assertEqual(res_patched_fail.status, "FAIL", f"Expected FAIL at +80.5s patched ({patch_id}), got {res_patched_fail}")

        # 3. Non-OpenCode quota provider (codex) keeps 35s unpatched window (not widened to 60s).
        self._write_caches(target_provider="codex", checked_offset_s=35.0)
        res_codex_warn = self._run_check_providers(now_offset_s=125.0, applied_patches=set())
        self.assertEqual(res_codex_warn.status, "WARN", f"Expected codex WARN at +35s, got {res_codex_warn}")

        self._write_caches(target_provider="codex", checked_offset_s=42.2)
        res_codex_fail = self._run_check_providers(now_offset_s=125.0, applied_patches=set())
        self.assertEqual(res_codex_fail.status, "FAIL", f"Expected codex FAIL at +42.2s, got {res_codex_fail}")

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

        # 4. read_server_probe_timeout_s ASCII-only digits (t3-verify:685):
        #    Unicode superscripts like "²" or Arabic-Indic digits MUST NOT crash int() and must fall back to default_s.
        for bad_timeout in ("²", "60000²", "٦٠٠٠٠", "60000\n", "-60000", ""):
            with (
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
            self.assertEqual(got, 15.0, f"Expected default 15.0 for non-ASCII/invalid {bad_timeout!r}, got {got}")

        # Huge ASCII digit string must cap safely at 300.0 without hitting Python int-string limit
        with (
            mock.patch.object(
                t3v,
                "read_runtime_probe_env",
                return_value=({"T3CODE_OPENCODE_PROBE_TIMEOUT_MS": "9" * 5000}, "server_proc"),
            ),
            mock.patch.dict(os.environ, {}, clear=False),
        ):
            os.environ.pop("T3CODE_OPENCODE_PROBE_TIMEOUT_MS", None)
            got_huge = t3v.read_server_probe_timeout_s(
                self.runtime,
                "opencode",
                15.0,
                applied_patches={"local-opencode-cold-start"},
                probe_kind="usage",
            )
        self.assertEqual(got_huge, 300.0)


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
                con.execute("CREATE TABLE projection_projects (project_id TEXT)")
                con.execute("INSERT INTO projection_projects VALUES ('proj-1')")
                con.commit()
            finally:
                con.close()

            (caches / "antigravity.json").write_text(
                json.dumps(
                    {
                        "models": [
                            {"slug": "gemini-4-neon"},
                            {"slug": "gemini-4-carbon"},
                            {"slug": "gemini-helium"},
                        ]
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
                con.execute("CREATE TABLE projection_projects (project_id TEXT)")
                con.execute("INSERT INTO projection_projects VALUES ('proj-1')")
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
            (caches / "codex.json").write_text('{"models": "not-a-list"}', encoding="utf-8")
            (caches / "opencode.json").write_text('{"models": ["not-a-dict"]}', encoding="utf-8")
            (caches / "pi.json").write_text('{"models": [{"slug": "openai-codex/gpt-5.6-luna"}]}', encoding="utf-8")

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
                (caches / f"{inst}.json").write_text(json.dumps({"models": [{"slug": slug}]}), encoding="utf-8")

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

        # 3. Must-fix #2: Non-empty regular mcp_config.json and hooks.json MUST NOT be overwritten under --fix,
        #    while 0-byte / whitespace-only placeholder files ARE cleanly replaced with symlinks.
        for cfg_name in ("mcp_config.json", "hooks.json"):
            p = self.cfg_dir / cfg_name
            p.unlink()
            custom_content = '{"custom": true}\n'
            p.write_text(custom_content, encoding="utf-8")
            res_nonempty = self._run_check(do_fix=True)
            self.assertEqual(res_nonempty.status, "FAIL", f"Non-empty {cfg_name} must fail closed under --fix")
            self.assertTrue(any("Refusing to overwrite non-empty regular file" in d for d in res_nonempty.details))
            self.assertFalse(p.is_symlink())
            self.assertEqual(p.read_text(encoding="utf-8"), custom_content)

            # Whitespace-only / 0-byte placeholder IS safely replaced with symlink under --fix
            p.write_text("  \n", encoding="utf-8")
            res_empty = self._run_check(do_fix=True)
            self.assertEqual(res_empty.status, "PASS", f"Empty placeholder {cfg_name} should relink, got {res_empty}")
            self.assertTrue(p.is_symlink())
            self.assertEqual(p.resolve(), (self.gemini_cfg / cfg_name).resolve())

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


if __name__ == "__main__":
    unittest.main()
