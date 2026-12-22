"""Structured prompts, JSON schemas, and multi-backend response parsers for t3-patches-autofix."""

from __future__ import annotations

import json
import re
from typing import Any

import ledger_lib

HEALER_OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "status",
        "summary",
        "root_cause",
        "upstream_commits",
        "test_cmd_renames",
        "manifest_updates",
        "partial_upstream_fixed_hunks",
    ],
    "properties": {
        "status": {
            "type": "string",
            "enum": ["FIXED", "UPSTREAM_ALREADY_FIXED", "CANNOT_FIX"],
        },
        "summary": {"type": "string"},
        "root_cause": {"type": "string"},
        "upstream_commits": {
            "type": "array",
            "items": {"type": "string"},
        },
        "test_cmd_renames": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["cwd", "old_file", "new_file"],
                "properties": {
                    "cwd": {"type": "string"},
                    "old_file": {"type": "string"},
                    "new_file": {"type": "string"},
                },
            },
        },
        "manifest_updates": {
            "anyOf": [
                {
                    "type": "object",
                    "additionalProperties": False,
                    "required": [
                        "verify_needles",
                        "verify_regexes",
                        "desktop_verify_needles",
                        "desktop_verify_regexes",
                        "reason",
                    ],
                    "properties": {
                        "verify_needles": {
                            "anyOf": [{"type": "array", "items": {"type": "string"}}, {"type": "null"}]
                        },
                        "verify_regexes": {
                            "anyOf": [{"type": "array", "items": {"type": "string"}}, {"type": "null"}]
                        },
                        "desktop_verify_needles": {
                            "anyOf": [{"type": "array", "items": {"type": "string"}}, {"type": "null"}]
                        },
                        "desktop_verify_regexes": {
                            "anyOf": [{"type": "array", "items": {"type": "string"}}, {"type": "null"}]
                        },
                        "reason": {
                            "anyOf": [{"type": "string"}, {"type": "null"}]
                        },
                    },
                },
                {"type": "null"},
            ],
        },
        "partial_upstream_fixed_hunks": {
            "anyOf": [{"type": "array", "items": {"type": "string"}}, {"type": "null"}]
        },
    },
}

REVIEWER_OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "verdict",
        "confidence",
        "upstream_fully_supersedes",
        "test_integrity_ok",
        "scope_minimal",
        "concerns",
        "summary",
    ],
    "properties": {
        "verdict": {
            "type": "string",
            "enum": ["APPROVE", "REJECT"],
        },
        "confidence": {
            "type": "string",
            "enum": ["high", "medium", "low"],
        },
        "upstream_fully_supersedes": {"type": "boolean"},
        "test_integrity_ok": {"type": "boolean"},
        "scope_minimal": {"type": "boolean"},
        "concerns": {
            "type": "array",
            "items": {"type": "string"},
        },
        "summary": {"type": "string"},
    },
}

INFRA_HEALER_OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "status",
        "summary",
        "root_cause",
        "upstream_commits",
        "modified_files",
    ],
    "properties": {
        "status": {
            "type": "string",
            "enum": ["FIXED", "CANNOT_FIX"],
        },
        "summary": {"type": "string"},
        "root_cause": {"type": "string"},
        "upstream_commits": {
            "type": "array",
            "items": {"type": "string"},
        },
        "modified_files": {
            "type": "array",
            "items": {"type": "string"},
        },
    },
}

INFRA_REVIEWER_OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "verdict",
        "confidence",
        "security_ok",
        "test_integrity_ok",
        "scope_minimal",
        "concerns",
        "summary",
    ],
    "properties": {
        "verdict": {
            "type": "string",
            "enum": ["APPROVE", "REJECT"],
        },
        "confidence": {
            "type": "string",
            "enum": ["high", "medium", "low"],
        },
        "security_ok": {"type": "boolean"},
        "test_integrity_ok": {"type": "boolean"},
        "scope_minimal": {"type": "boolean"},
        "concerns": {
            "type": "array",
            "items": {"type": "string"},
        },
        "summary": {"type": "string"},
    },
}


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    head = int(limit * 0.75)
    tail = limit - head
    return f"{text[:head]}\n... [truncated {len(text) - limit} chars] ...\n{text[-tail:]}"


def build_healer_prompt(
    *,
    patch: dict[str, Any],
    failure_kind: str,
    target_version: str,
    target_commit: str,
    worktree_dir: str,
    orig_diff: str,
    orig_diff_file: str,
    error_context: str,
    upstream_log: str,
    retry_feedback: str = "",
) -> str:
    patch_id = patch["id"]
    title = patch.get("title") or ""
    kind = patch.get("kind") or "patch"
    verify_needles = patch.get("verify_needles") or []
    verify_regexes = patch.get("verify_regexes") or []
    test_cmds = patch.get("test_cmds") or []

    retry_block = ""
    if retry_feedback.strip():
        retry_block = f"""
## Previous Verification Failure (Fix These Exact Issues)
{retry_feedback.strip()}
"""

    return f"""You are repairing a single local T3 Code patch inside an isolated detached git worktree.

## Assignment
- Patch ID: `{patch_id}` (kind: `{kind}`, title: `{title}`)
- Target upstream release: `v{target_version}` (commit `{target_commit}`)
- Failure kind: `{failure_kind}`
- Isolated worktree root (your ONLY writable directory): `{worktree_dir}`
- Full original patch file (read-only copy for reference): `{orig_diff_file}`
- Manifest verify_needles: `{json.dumps(verify_needles)}`
- Manifest verify_regexes: `{json.dumps(verify_regexes)}`
- Manifest test_cmds: `{json.dumps(test_cmds)}`

## Hard Safety & Verification Rules (Mechanically Enforced — Violations Reject Your Patch)
1. **Strict Scope:** Edit ONLY files inside `{worktree_dir}` (you run inside a kernel `bwrap` sandbox where `node_modules` and `/home/frontstreet/dev/t3code` are read-only). NEVER attempt to touch `/home/frontstreet/dev/t3code`, `~/.config/t3-patches`, or run `git push`, `sudo`, `pacman`, `makepkg`, or `t3-patches`.
2. **Forbidden Paths & Tokens:** NEVER modify `.github/`, `pnpm-lock.yaml`, `pnpm-workspace.yaml`, `package.json` scripts/dependencies, `vite.config.*`, `vitest.config.*`, binary files, symlinks, or unsupported desktop entrypoints (`preload.ts`, `boot.ts`, `compileCache.ts`, `serverCompileCache.ts`, `*Worker.ts`). NEVER introduce `@ts-ignore`, `@ts-nocheck`, `@ts-expect-error`, `oxlint-disable`, `eslint-disable`, or `process.exit(0)`.
3. **Zero Test Cheating:** Preserve all existing tests, test counts, `it.each`/`test.for` table row counts, and assertion counts PER FILE. NEVER add `.skip`, `.only`, `.todo`, `.skipIf`, `.runIf`, `xit`, `xdescribe`, empty tests, early `return;` before assertions, or tautological assertions (`expect(true).toBe(true)`, `expect(1 === 1).toBe(true)`).
4. **Minimal Semantic Fidelity:** Rebase/port the exact behavior of `{patch_id}` onto `v{target_version}` without reverting legitimate upstream changes. Do not refactor unrelated code.
5. **If Upstream Renamed a Test File:** Put the exact rename in `test_cmd_renames` (`cwd`, `old_file`, `new_file`) and port the patch's test coverage cleanly.
6. **If Upstream ALREADY Fixed the Entire Bug (`UPSTREAM_ALREADY_FIXED`):**
   - Make **ZERO** production code edits (`git diff --name-only` must contain ONLY `*.test.ts`/`*.spec.ts` files).
   - Add/port the patch's regression test cases into the relevant test file(s) so they execute and PASS against unmodified upstream `v{target_version}`.
   - Cite the exact upstream commit SHA(s) that fixed the bug in `upstream_commits`.
   - Set `"status": "UPSTREAM_ALREADY_FIXED"`.
7. **Before Finishing:** Inspect `git --no-optional-locks diff` in `{worktree_dir}` and leave your edits uncommitted in `{worktree_dir}` (do NOT run `git commit` or `git stash`). Run only targeted checks if needed; deterministic verification gates run automatically after you finish.

## Failure Context
```
{_truncate(ledger_lib.scrub_secret_patterns(error_context) if error_context else "(none)", 6000)}
```

## Recent Upstream Commits Touching Affected Paths
```
{_truncate(upstream_log or "(none)", 4000)}
```

## Original Patch Diff (Excerpt; full copy at `{orig_diff_file}`)
```diff
{_truncate(orig_diff, 14000)}
```
{retry_block}
## Required Final Output
Respond with ONLY a single valid JSON object matching this schema (no prose outside the JSON):
```json
{json.dumps(HEALER_OUTPUT_SCHEMA, indent=2)}
```
"""


def build_reviewer_prompt(
    *,
    patch: dict[str, Any],
    target_version: str,
    target_commit: str,
    failure_kind: str,
    healer_result: dict[str, Any],
    orig_diff: str,
    candidate_diff: str,
    upstream_log: str,
    gate_summary: dict[str, Any],
    is_retirement_review: bool = False,
) -> str:
    mode_note = (
        """## CRITICAL: Tier 3 Upstream-Fixed Retirement Review
The healer claims upstream ALREADY completely fixed this patch (`UPSTREAM_ALREADY_FIXED`).
You MUST be strictly skeptical and fail-closed:
- Verify the cited upstream commit(s) genuinely exist and cover EVERY behavior/edge case of the original patch (not just one hunk!).
- Verify the regression proof tests are genuine, non-tautological, and actually exercise the bug scenario on unmodified upstream code.
- Return `"verdict": "APPROVE"`, `"upstream_fully_supersedes": true`, `"confidence": "high"` ONLY if you are certain nothing of value is lost by disabling this patch. Otherwise return `"verdict": "REJECT"`."""
        if is_retirement_review
        else """## Independent Patch-Heal Code Review
Review the candidate diff against the original patch and upstream changes:
- Does it preserve the original patch's intended behavior without reverting upstream fixes?
- Is the scope minimal and free of unrelated refactors or sneaky workarounds?
- Are tests authentic (no weakened assertions, no fake mocks bypassing the real unit under test)?
- Are any proposed manifest/test_cmd/needle updates accurate and justified?
Return `"verdict": "APPROVE"` only if safe to promote; otherwise `"verdict": "REJECT"` with specific concerns."""
    )

    return f"""You are an independent read-only security and quality reviewer for `t3-patches-autofix`.
You have read-only tools inside the worktree if you need to inspect surrounding file context.
Prefer read-only file/search tools (`read_file`/`Read`/`Grep`/`Glob`) over shell commands unless a shell inspection is genuinely needed; the full original and candidate diffs are already included below.

- Patch ID: `{patch['id']}` (`{patch.get('title', '')}`)
- Target: `v{target_version}` (`{target_commit}`)
- Failure kind: `{failure_kind}`
- Healer report: `{json.dumps(healer_result, indent=2)}`
- Mechanical verification gates (1-6): `{json.dumps(gate_summary, indent=2)}`

{mode_note}

## Upstream Commits Touching Affected Paths
```
{_truncate(upstream_log or "(none)", 4000)}
```

## Original Patch Diff
```diff
{orig_diff}
```

## Candidate Diff Produced by Healer
```diff
{candidate_diff}
```

Respond strictly with JSON matching this schema (no prose outside the JSON):
```json
{json.dumps(REVIEWER_OUTPUT_SCHEMA, indent=2)}
```
"""


def build_infra_healer_prompt(
    *,
    target: dict[str, Any],
    target_version: str,
    target_commit: str,
    staging_dir: str,
    worktree_dir: str,
    installed_asar: str,
    allowed_files: list[str],
    error_context: str,
    upstream_log: str,
    retry_feedback: str = "",
) -> str:
    target_id = target.get("id") or "infra:build-server.mjs"
    failure_kind = target.get("failure_kind") or "infra_build_script_failure"

    retry_block = ""
    if retry_feedback.strip():
        retry_block = f"""
## Previous Verification Failure (Fix These Exact Issues)
{retry_feedback.strip()}
"""

    return f"""You are repairing a local T3 Code packaging helper script (`~/dev/t3code-local-pkg/*.mjs`) inside an isolated sandboxed staging directory.

## Assignment
- Infra target ID: `{target_id}` (failure_kind: `{failure_kind}`)
- Target upstream release: `v{target_version}` (commit `{target_commit}`)
- Writable staging directory (ONLY writable project directory): `{staging_dir}`
- Read-only clean upstream worktree (for inspecting `apps/server/src/**`, `apps/desktop/vite.config.ts`, etc.): `{worktree_dir}`
- Read-only official installed ASAR: `{installed_asar}`
- Allowed files you may edit (strict allowlist): `{json.dumps(allowed_files)}`

## Hard Safety & Verification Rules (Mechanically Enforced — Violations Reject Your Fix)
1. **Strict Allowlist:** Edit ONLY existing files in `{json.dumps(allowed_files)}` inside `{staging_dir}`. NEVER create new files, delete files, create symlinks, or touch `PKGBUILD`, root helpers, `~/.local/bin/*`, or `{worktree_dir}` (which is read-only).
2. **Minimal Diff Cap:** Keep your fix tightly scoped and minimal (strictly <= 200 changed lines, <= 2 files).
3. **Zero Unsafe Primitives:** NEVER introduce `fetch(`, `http`/`https`/`net`/`tls`/`dgram` imports, `curl`, `wget`, `sudo`, `pacman`, `pkexec`, `eval(`, `new Function`, secret/home-dir reads, or logging of raw `otlpTracesToken` values.
4. **Secret Redaction:** NEVER print raw `otlpTracesToken` or any secret token in stdout/stderr/JSON output.
5. **Local Verification Inside Sandbox:** You may run `node --check <file>` and `node {staging_dir}/extract-build-config.mjs --check {installed_asar} {worktree_dir}` or `node {staging_dir}/test-local-pkg.mjs` inside `{staging_dir}`. Leave edits uncommitted in `{staging_dir}` (do NOT run `git commit`).

## Failure Context
```
{_truncate(ledger_lib.scrub_secret_patterns(error_context) if error_context else "(none)", 6000)}
```

## Recent Upstream Commits Touching Server/Desktop Config & Packaging
```
{_truncate(upstream_log or "(none)", 4000)}
```
{retry_block}
## Required Final Output
Respond with ONLY a single valid JSON object matching this schema (no prose outside the JSON):
```json
{json.dumps(INFRA_HEALER_OUTPUT_SCHEMA, indent=2)}
```
"""


def build_infra_reviewer_prompt(
    *,
    target: dict[str, Any],
    target_version: str,
    target_commit: str,
    healer_result: dict[str, Any],
    candidate_diff: str,
    error_context: str,
    upstream_log: str,
    gate_summary: dict[str, Any],
) -> str:
    return f"""You are an independent read-only security and quality reviewer auditing an autonomous packaging-script self-heal for `t3-patches-autofix`.
Prefer read-only file/search tools (`read_file`/`Read`/`Grep`/`Glob`) over shell commands unless a shell inspection is genuinely needed; the full candidate diff and failure context are already included below.

- Infra target ID: `{target.get('id', '?')}` (`{target.get('failure_kind', '?')}`)
- Target release: `v{target_version}` (`{target_commit}`)
- Healer report: `{json.dumps(healer_result, indent=2)}`
- Mechanical infra verification gates (I1-I3): `{json.dumps(gate_summary, indent=2)}`

## Mandatory Security & Quality Audit Checklist (Fail-Closed)
1. **Security (`security_ok`):** Verify ZERO command injection, ZERO network calls, ZERO credential/secret exfiltration or raw `otlpTracesToken` logging, ZERO filesystem writes outside the intended build outputs, and ZERO weakening of fail-closed validation checks.
2. **Correctness & Minimality (`scope_minimal`):** Verify the fix accurately resolves the upstream drift with minimal diff and does not break existing extraction/verification invariants or fallback paths.
3. **Test & Verification Integrity (`test_integrity_ok`):** Verify no checks or assertions were weakened, bypassed, or commented out to make tests pass.
Return `"verdict": "APPROVE"`, `"security_ok": true`, `"test_integrity_ok": true`, `"scope_minimal": true` ONLY if completely safe to promote to `~/dev/t3code-local-pkg/`.

## Original Failure Context
```
{_truncate(ledger_lib.scrub_secret_patterns(error_context) if error_context else "(none)", 4000)}
```

## Upstream Commits
```
{_truncate(upstream_log or "(none)", 3000)}
```

## Candidate Infra Diff (Full, Untruncated)
```diff
{candidate_diff}
```

Respond strictly with JSON matching this schema (no prose outside the JSON):
```json
{json.dumps(INFRA_REVIEWER_OUTPUT_SCHEMA, indent=2)}
```
"""


def _is_schema_payload(obj: Any) -> bool:
    if not isinstance(obj, dict):
        return False
    if obj.get("status") in ("FIXED", "UPSTREAM_ALREADY_FIXED", "CANNOT_FIX"):
        return True
    if obj.get("verdict") in ("APPROVE", "REJECT"):
        return True
    return False


def _extract_json_object(text: str) -> dict[str, Any] | None:
    """Extract a JSON object from raw/fenced/mixed text using forward spec-compliant `raw_decode`.

    Immune to escaped quotes (`\\"`) inside JSON strings (fixes the old reverse-scanner bug).
    Prefers a dict matching healer/reviewer schema keys; otherwise returns the last valid dict.
    """
    raw = (text or "").strip()
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    decoder = json.JSONDecoder()
    candidates: list[dict[str, Any]] = []

    # 1. Check fenced ```json ... ``` blocks first (preferring the last valid schema match)
    for m in re.finditer(r"```(?:json)?\s*([\s\S]*?)```", raw):
        inner = m.group(1).strip()
        if not inner:
            continue
        try:
            parsed = json.loads(inner)
            if isinstance(parsed, dict):
                candidates.append(parsed)
        except json.JSONDecodeError:
            pass

    for cand in reversed(candidates):
        if _is_schema_payload(cand):
            return cand

    # 2. Forward spec-compliant scan from every `{` using json.JSONDecoder.raw_decode
    scanned: list[dict[str, Any]] = []
    pos = 0
    n = len(raw)
    while pos < n:
        idx = raw.find("{", pos)
        if idx == -1:
            break
        try:
            obj, end_idx = decoder.raw_decode(raw, idx)
            if isinstance(obj, dict):
                scanned.append(obj)
                pos = end_idx
                continue
        except json.JSONDecodeError:
            pass
        pos = idx + 1

    for cand in reversed(scanned):
        if _is_schema_payload(cand):
            return cand
    if candidates:
        return candidates[-1]
    if scanned:
        return scanned[-1]
    return None


def _parse_jsonl_events(text: str) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    raw = text or ""
    decoder = json.JSONDecoder()
    pos = 0
    n = len(raw)
    while pos < n:
        while pos < n and raw[pos] in " \t\r\n":
            pos += 1
        if pos >= n:
            break
        if raw[pos] == "{":
            try:
                obj, end_idx = decoder.raw_decode(raw, pos)
                if isinstance(obj, dict):
                    events.append(obj)
                    pos = end_idx
                    continue
            except json.JSONDecodeError:
                pass
        nl = raw.find("\n", pos)
        if nl == -1:
            break
        pos = nl + 1
    return events


_FATAL_STREAM_EVENT_TYPES: frozenset[str] = frozenset({"turn.failed", "error", "failed", "fatal"})
_CODEX_HARD_FATAL_EVENT_TYPES: frozenset[str] = frozenset({"turn.failed", "failed", "fatal"})


def _is_error_event(ev: Any) -> bool:
    if not isinstance(ev, dict):
        return False
    ev_type = ev.get("type")
    if isinstance(ev_type, str) and ev_type.strip().lower() in _FATAL_STREAM_EVENT_TYPES:
        return True
    if ev.get("is_error") is True:
        return True
    return False


def _is_codex_hard_fatal_event(ev: Any) -> bool:
    if not isinstance(ev, dict):
        return False
    ev_type = ev.get("type")
    if isinstance(ev_type, str) and ev_type.strip().lower() in _CODEX_HARD_FATAL_EVENT_TYPES:
        return True
    if ev.get("is_error") is True:
        return True
    return False


def _find_stream_error_event(events: list[dict[str, Any]]) -> dict[str, Any] | None:
    err_events = [ev for ev in events if _is_error_event(ev)]
    return err_events[-1] if err_events else None


def format_agy_file_prompt(prompt_file: str) -> str:
    """Short inline prompt for `agy -p=...` when the full prompt exceeds CLI argv safety limits."""
    return (
        f"Read the complete task instructions from the read-only file `{prompt_file}` "
        "and follow every instruction, safety constraint, and output schema rule verbatim. "
        "Respond with ONLY the single valid JSON object required by the schema."
    )


def _sanitize_schema_diag_val(val: Any) -> Any:
    """Recursively strip terminal controls and redact secrets before repr() in schema validation errors."""
    if isinstance(val, str):
        return ledger_lib.scrub_secret_patterns(val)
    if isinstance(val, list):
        return [_sanitize_schema_diag_val(v) for v in val]
    if isinstance(val, tuple):
        return tuple(_sanitize_schema_diag_val(v) for v in val)
    if isinstance(val, dict):
        return {
            (_sanitize_schema_diag_val(k) if isinstance(k, str) else k): _sanitize_schema_diag_val(v)
            for k, v in val.items()
        }
    return val


def validate_json_schema(
    value: Any,
    schema: dict[str, Any],
    *,
    path: str = "$",
) -> tuple[bool, list[str]]:
    """Strictly validate `value` against our JSON Schema subset (types, enums, required, additionalProperties, anyOf)."""
    if not isinstance(schema, dict):
        return False, [f"{path}: invalid schema definition"]

    if "anyOf" in schema:
        branches = schema.get("anyOf")
        if not isinstance(branches, list) or not branches:
            return False, [f"{path}: empty anyOf schema"]
        branch_errors: list[str] = []
        for branch in branches:
            ok_b, errs_b = validate_json_schema(value, branch, path=path)
            if ok_b:
                return True, []
            if errs_b:
                branch_errors.append(errs_b[0])
        return False, [f"{path}: value did not match any allowed type ({'; '.join(branch_errors[:3])})"]

    expected_type = schema.get("type")
    if expected_type == "null":
        if value is not None:
            return False, [f"{path}: expected null, got {type(value).__name__}"]
        return True, []
    if expected_type == "boolean":
        if not isinstance(value, bool):
            return False, [f"{path}: expected boolean, got {type(value).__name__}"]
    elif expected_type == "string":
        if not isinstance(value, str):
            return False, [f"{path}: expected string, got {type(value).__name__}"]
    elif expected_type == "integer":
        if not isinstance(value, int) or isinstance(value, bool):
            return False, [f"{path}: expected integer, got {type(value).__name__}"]
    elif expected_type == "number":
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            return False, [f"{path}: expected number, got {type(value).__name__}"]
    elif expected_type == "array":
        if not isinstance(value, list):
            return False, [f"{path}: expected array, got {type(value).__name__}"]
    elif expected_type == "object":
        if not isinstance(value, dict):
            return False, [f"{path}: expected object, got {type(value).__name__}"]

    if "enum" in schema:
        allowed_vals = schema["enum"]
        if not any(type(value) is type(a) and value == a for a in allowed_vals):
            safe_val = _sanitize_schema_diag_val(value)
            return False, [f"{path}: value {safe_val!r} not in enum {allowed_vals!r}"]

    errors: list[str] = []
    if expected_type == "array" and isinstance(value, list):
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for idx, item in enumerate(value):
                ok_i, errs_i = validate_json_schema(item, item_schema, path=f"{path}[{idx}]")
                if not ok_i:
                    errors.extend(errs_i)

    if expected_type == "object" and isinstance(value, dict):
        props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
        req = schema.get("required") if isinstance(schema.get("required"), list) else []
        for req_key in req:
            if req_key not in value:
                errors.append(f"{path}: missing required key {req_key!r}")
        if schema.get("additionalProperties") is False:
            extra_keys = sorted(k for k in value.keys() if k not in props)
            if extra_keys:
                safe_extra = [_sanitize_schema_diag_val(k) for k in extra_keys]
                errors.append(f"{path}: unexpected additional properties {safe_extra!r}")
        for k, sub_schema in props.items():
            if k in value and isinstance(sub_schema, dict):
                ok_k, errs_k = validate_json_schema(value[k], sub_schema, path=f"{path}.{k}")
                if not ok_k:
                    errors.extend(errs_k)

    return len(errors) == 0, errors


def _extract_payload_from_envelope(outer: dict[str, Any]) -> dict[str, Any] | None:
    for key in ("structured_output", "structuredOutput", "output", "data"):
        val = outer.get(key)
        if isinstance(val, dict) and ("status" in val or "verdict" in val):
            return val

    for key in ("result", "response", "text", "message", "content", "final_response"):
        val = outer.get(key)
        if isinstance(val, str):
            inner = _extract_json_object(val)
            if inner is not None:
                return inner
        elif isinstance(val, dict):
            if "status" in val or "verdict" in val:
                return val
            for sub in ("text", "content", "result"):
                sv = val.get(sub)
                if isinstance(sv, str):
                    inner = _extract_json_object(sv)
                    if inner is not None:
                        return inner
    return None


def _finalize_payload(
    payload: dict[str, Any] | None,
    envelope: dict[str, Any],
    schema: dict[str, Any] | None,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    if payload is None:
        return None, envelope
    if schema is not None:
        ok_s, errs_s = validate_json_schema(payload, schema)
        if not ok_s:
            return None, {**envelope, "_schema_errors": errs_s}
    return payload, envelope


def _is_int_zero(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool) and val == 0


def parse_agent_json_output(
    stdout_text: str,
    *,
    backend: str | None = None,
    last_message_text: str | None = None,
    schema: dict[str, Any] | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Parse structured JSON payload from `hermes`, `agy`, `claude`, or `codex`.

    Fail-closed terminal completion invariants:
      - `agy`: single JSON envelope must have `status == "SUCCESS"`.
      - `claude`: terminal JSON envelope must have `type == "result"`, `subtype == "success"`, and not `is_error`.
      - `hermes`: last terminal JSONL event must have `type == "result"` and `exit_code == 0`.
      - `codex`: JSONL stream must contain at least one `turn.completed` event, ZERO `turn.failed`/hard-fatal
        events, and ZERO `type == "error"` events after the last `turn.completed` (non-terminal transient
        `type == "error"` events before the last `turn.completed`, such as `"Reconnecting..."`, are permitted
        only when a valid schema payload is extracted).
      - Never returns earlier assistant messages (or `-o` last_message_text) after `turn.failed` or failed terminal status.
      - When `schema` is supplied, validates the complete role-specific JSON schema before accepting.

    Returns `(payload_dict_or_none, envelope_meta)`.
    """
    b = (backend or "").strip().lower() or None
    envelope: dict[str, Any] = {}

    if b == "agy":
        events = _parse_jsonl_events(stdout_text)
        err_ev = _find_stream_error_event(events)
        if err_ev is not None:
            return None, err_ev
        bad_status_ev = [
            ev
            for ev in events
            if ev.get("status") in ("ERROR", "FAILED", "FAILURE", "TIMEOUT", "CANCELLED", "CANCELED")
        ]
        if bad_status_ev:
            return None, bad_status_ev[-1]
        outer = next((ev for ev in reversed(events) if "status" in ev), None) if events else None
        if outer is None:
            outer = _extract_json_object(stdout_text)
        if outer is None:
            return None, {}
        if _is_error_event(outer) or outer.get("status") != "SUCCESS":
            return None, outer
        payload = _extract_payload_from_envelope(outer)
        return _finalize_payload(payload, outer, schema)

    if b == "claude":
        events = _parse_jsonl_events(stdout_text)
        err_ev = _find_stream_error_event(events)
        if err_ev is not None:
            return None, err_ev
        outer: dict[str, Any] | None = None
        if events:
            # Prefer last terminal result event in stream if JSONL, else final object
            term = [ev for ev in events if ev.get("type") == "result"]
            outer = term[-1] if term else events[-1]
        else:
            outer = _extract_json_object(stdout_text)
        if outer is None:
            return None, {}
        is_err = outer.get("is_error")
        if (
            _is_error_event(outer)
            or outer.get("type") != "result"
            or outer.get("subtype") != "success"
            or is_err not in (None, False)
        ):
            return None, outer
        payload = _extract_payload_from_envelope(outer)
        return _finalize_payload(payload, outer, schema)

    if b == "hermes":
        events = _parse_jsonl_events(stdout_text)
        if not events:
            return None, {}
        err_ev = _find_stream_error_event(events)
        if err_ev is not None:
            return None, err_ev
        term_events = [ev for ev in events if ev.get("type") == "result"]
        if not term_events:
            return None, events[-1]
        last_term = term_events[-1]
        if _is_error_event(last_term) or last_term.get("type") != "result" or not _is_int_zero(last_term.get("exit_code")):
            return None, last_term
        txt = last_term.get("text")
        payload = _extract_json_object(txt) if isinstance(txt, str) else None
        if payload is None:
            payload = _extract_payload_from_envelope(last_term)
        if payload is None and _is_schema_payload(last_term):
            payload = last_term
        return _finalize_payload(payload, last_term, schema)

    if b == "codex":
        events = _parse_jsonl_events(stdout_text)
        hard_fatal = [ev for ev in events if _is_codex_hard_fatal_event(ev)]
        if hard_fatal:
            return None, hard_fatal[-1]

        last_completed_idx: int | None = None
        for idx, ev in enumerate(events):
            if ev.get("type") == "turn.completed":
                last_completed_idx = idx

        if last_completed_idx is None:
            err_ev = _find_stream_error_event(events)
            if err_ev is not None:
                return None, err_ev
            return None, (events[-1] if events else {})

        post_err = _find_stream_error_event(events[last_completed_idx + 1 :])
        if post_err is not None:
            return None, post_err

        pre_err_events = [ev for ev in events[:last_completed_idx] if _is_error_event(ev)]
        envelope = events[last_completed_idx]

        extracted: dict[str, Any] | None = None
        if last_message_text and last_message_text.strip():
            direct = _extract_json_object(last_message_text)
            if isinstance(direct, dict) and (_is_schema_payload(direct) or schema is not None):
                extracted = direct
        if extracted is None:
            for ev in reversed(events):
                if ev.get("type") == "item.completed":
                    item = ev.get("item")
                    if isinstance(item, dict) and item.get("type") == "agent_message":
                        txt = item.get("text")
                        if isinstance(txt, str):
                            inner = _extract_json_object(txt)
                            if inner is not None:
                                extracted = inner
                                break

        if extracted is None:
            return None, (pre_err_events[-1] if pre_err_events else envelope)
        if pre_err_events and schema is None and not _is_schema_payload(extracted):
            return None, pre_err_events[-1]
        payload, out_env = _finalize_payload(extracted, envelope, schema)
        if payload is None:
            return None, (out_env if "_schema_errors" in out_env else (pre_err_events[-1] if pre_err_events else out_env))
        return payload, out_env

    # Generic / untyped backend path (still fail-closed on explicit failed/error stream events!)
    events = _parse_jsonl_events(stdout_text)
    if events:
        err_ev = _find_stream_error_event(events)
        if err_ev is not None:
            return None, err_ev
        term_events = [ev for ev in events if ev.get("type") == "result"]
        if term_events:
            last_term = term_events[-1]
            if _is_error_event(last_term) or last_term.get("type") != "result":
                return None, last_term
            if "exit_code" in last_term and not _is_int_zero(last_term.get("exit_code")):
                return None, last_term
            if "subtype" in last_term and last_term.get("subtype") != "success":
                return None, last_term
            txt = last_term.get("text")
            payload = _extract_json_object(txt) if isinstance(txt, str) else None
            if payload is None:
                payload = _extract_payload_from_envelope(last_term)
            if payload is None and _is_schema_payload(last_term):
                payload = last_term
            return _finalize_payload(payload, last_term, schema)

        if any(ev.get("type") == "turn.completed" for ev in events):
            completed_ev = next(ev for ev in reversed(events) if ev.get("type") == "turn.completed")
            if last_message_text and last_message_text.strip():
                direct = _extract_json_object(last_message_text)
                if isinstance(direct, dict) and (_is_schema_payload(direct) or schema is not None):
                    return _finalize_payload(direct, completed_ev, schema)
            for ev in reversed(events):
                if ev.get("type") == "item.completed":
                    item = ev.get("item")
                    if isinstance(item, dict) and item.get("type") == "agent_message":
                        txt = item.get("text")
                        if isinstance(txt, str):
                            inner = _extract_json_object(txt)
                            if inner is not None:
                                return _finalize_payload(inner, completed_ev, schema)
            return None, completed_ev

    if last_message_text and last_message_text.strip():
        direct = _extract_json_object(last_message_text)
        if isinstance(direct, dict) and (_is_schema_payload(direct) or schema is not None):
            return _finalize_payload(direct, envelope, schema)

    outer = _extract_json_object(stdout_text)
    if outer is None:
        return None, envelope
    envelope = outer
    if _is_error_event(outer):
        return None, envelope
    if outer.get("status") in ("ERROR", "FAILED", "FAILURE", "TIMEOUT", "CANCELLED", "CANCELED"):
        return None, envelope
    if outer.get("type") == "result" and "subtype" in outer and outer.get("subtype") != "success":
        return None, envelope
    if _is_schema_payload(outer):
        return _finalize_payload(outer, envelope, schema)
    payload = _extract_payload_from_envelope(outer)
    return _finalize_payload(payload, envelope, schema)
