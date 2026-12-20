#!/usr/bin/env node
/**
 * Inspect an installed T3 Code app.asar for version, commit hash, embedded
 * t3codeLocalPatches metadata, and presence of verify_needles / verify_regexes per patch.
 *
 * A patch is reported as `applied: true` when EITHER:
 *   1. It is stamped in `package.json#t3codeLocalPatches` for this exact
 *      `t3codeCommitHash` (and matching `patchSha256` for local patch files,
 *      or matching `overrideSha256`/`prHeadOid` for PR conflict overrides) —
 *      immune to Rolldown minifier symbol renames across nightly builds, OR
 *   2. All configured `verify_needles` and `verify_regexes` match in
 *      `apps/server/dist/**.{mjs,cjs,js}` (which also detects when an upstream
 *      release already merged the patch), provided local patch / PR override
 *      SHA has not drifted and no manifest regex is invalid.
 *
 * Usage:
 *   node inspect-asar-patches.mjs [--fast] <app.asar> [patches.json]
 */
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { loadAsar } from "./resolve-asar.mjs";

const asar = await loadAsar();

const rawArgs = process.argv.slice(2);
const fastMode = rawArgs.includes("--fast");
const posArgs = rawArgs.filter((a) => a !== "--fast");
const [asarPath, manifestPath] = posArgs;
if (!asarPath) {
  console.error("Usage: node inspect-asar-patches.mjs [--fast] <app.asar> [patches.json]");
  process.exit(2);
}

const SERVER_BUNDLE_RE = /\.[mc]?js$/;

function expandHome(p) {
  if (!p) return p;
  if (p === "~") return os.homedir();
  if (p.startsWith("~/")) return path.join(os.homedir(), p.slice(2));
  return p;
}

function sha256File(p) {
  return crypto.createHash("sha256").update(fs.readFileSync(p)).digest("hex");
}

function collectServerDistFiles(node, relPrefix, out) {
  if (!node?.files) return;
  for (const [name, child] of Object.entries(node.files)) {
    if (relPrefix === "apps/server/dist" && name === "client") continue;
    const relPath = `${relPrefix}/${name}`;
    if (child.files) {
      collectServerDistFiles(child, relPath, out);
    } else if (SERVER_BUNDLE_RE.test(name)) {
      out.push(relPath);
    }
  }
}

const pkg = JSON.parse(asar.extractFile(asarPath, "package.json").toString("utf8"));
const header = asar.getRawHeader(asarPath).header;
const distFiles = [];
collectServerDistFiles(
  header.files?.apps?.files?.server?.files?.dist,
  "apps/server/dist",
  distFiles,
);
distFiles.sort();

const desktopMainRel = "apps/desktop/dist-electron/main.cjs";
const hasDesktopMain = Boolean(
  header.files?.apps?.files?.desktop?.files?.["dist-electron"]?.files?.["main.cjs"],
);

const pkgVersion = pkg.buildVersion || pkg.version || null;
const result = {
  version: pkgVersion,
  commitHash: pkg.t3codeCommitHash || null,
  stampedPatches: pkg.t3codeLocalPatches || null,
  desktopMainPatched: Boolean(pkg.t3codeLocalDesktopMainPatched),
  hasDesktopMain,
  serverChunkCount: distFiles.length,
  invalidRegexes: [],
  checks: {},
};

if (manifestPath) {
  if (!fs.existsSync(manifestPath) || !fs.statSync(manifestPath).isFile()) {
    console.error(`Patch manifest not found: ${manifestPath}`);
    process.exit(2);
  }
  const manifest = JSON.parse(fs.readFileSync(manifestPath, "utf8"));
  const overridesDir =
    process.env.T3_PATCHES_OVERRIDES_DIR ||
    path.join(path.dirname(path.resolve(manifestPath)), "overrides");
  const enabled = (manifest.patches || []).filter((p) => p.enabled !== false);
  const serverNeedles = new Set();
  const serverRegexSpecs = new Map();
  const desktopNeedles = new Set();
  const desktopRegexSpecs = new Map();
  const patchesWithInvalidRegex = new Set();

  const serverRegexErrors = new Map();
  const desktopRegexErrors = new Map();

  for (const p of enabled) {
    for (const n of p.verify_needles || []) serverNeedles.add(n);
    for (const r of p.verify_regexes || []) {
      if (!serverRegexSpecs.has(r)) {
        try {
          serverRegexSpecs.set(r, new RegExp(r));
        } catch (err) {
          serverRegexSpecs.set(r, null);
          serverRegexErrors.set(r, String(err?.message ?? err));
        }
      }
      if (serverRegexSpecs.get(r) === null) {
        patchesWithInvalidRegex.add(p.id);
        result.invalidRegexes.push({
          id: p.id,
          target: "server",
          pattern: r,
          error: serverRegexErrors.get(r),
        });
      }
    }
    for (const n of p.desktop_verify_needles || []) desktopNeedles.add(n);
    for (const r of p.desktop_verify_regexes || []) {
      if (!desktopRegexSpecs.has(r)) {
        try {
          desktopRegexSpecs.set(r, new RegExp(r));
        } catch (err) {
          desktopRegexSpecs.set(r, null);
          desktopRegexErrors.set(r, String(err?.message ?? err));
        }
      }
      if (desktopRegexSpecs.get(r) === null) {
        patchesWithInvalidRegex.add(p.id);
        result.invalidRegexes.push({
          id: p.id,
          target: "desktop",
          pattern: r,
          error: desktopRegexErrors.get(r),
        });
      }
    }
  }

  const serverNeedleHits = new Map();
  const serverRegexHits = new Map();
  const desktopNeedleHits = new Map();
  const desktopRegexHits = new Map();
  const stampedList = Array.isArray(pkg.t3codeLocalPatches) ? pkg.t3codeLocalPatches : [];

  const stampEvals = enabled.map((p) => {
    const stampEntry = stampedList.find((s) => s.id === p.id) || null;
    // Fail closed: when package.json carries t3codeCommitHash, stampEntry MUST carry
    // a matching builtForCommit; only fall back to builtForVersion if commitHash is absent.
    const stampCommitOk = Boolean(
      stampEntry &&
        (pkg.t3codeCommitHash
          ? Boolean(stampEntry.builtForCommit) && stampEntry.builtForCommit === pkg.t3codeCommitHash
          : Boolean(pkgVersion) &&
            Boolean(stampEntry.builtForVersion) &&
            stampEntry.builtForVersion === pkgVersion),
    );

    let patchShaCurrent = null;
    let overrideShaCurrent = null;
    let overrideActive = false;
    let stampShaOk = true;

    if (p.kind === "patch") {
      const rawPatchPath = typeof p.path === "string" ? p.path.trim() : "";
      if (!rawPatchPath) {
        // Fail closed when a configured local patch entry is missing `path`.
        stampShaOk = false;
      } else {
        const pfile = expandHome(rawPatchPath);
        if (!fs.existsSync(pfile) || !fs.statSync(pfile).isFile()) {
          // Fail closed when a configured local patch file is missing on disk.
          stampShaOk = false;
        } else {
          patchShaCurrent = sha256File(pfile);
          if (stampEntry && (!stampEntry.patchSha256 || stampEntry.patchSha256 !== patchShaCurrent)) {
            stampShaOk = false;
          }
        }
      }
    } else if (p.kind === "pr") {
      const ovPatchPath = path.join(overridesDir, `${p.id}.patch`);
      const ovMetaPath = path.join(overridesDir, `${p.id}.json`);
      const hasOvPatch = fs.existsSync(ovPatchPath);
      const hasOvMeta = fs.existsSync(ovMetaPath);
      let ovMeta = null;
      if (hasOvPatch !== hasOvMeta) {
        // Fail closed on orphaned single-file PR override artifacts.
        stampShaOk = false;
      } else if (hasOvPatch && hasOvMeta) {
        try {
          ovMeta = JSON.parse(fs.readFileSync(ovMetaPath, "utf8"));
          overrideShaCurrent = sha256File(ovPatchPath);
          const metaShaOk = !ovMeta?.override_sha256 || ovMeta.override_sha256 === overrideShaCurrent;
          overrideActive = metaShaOk;
          if (!metaShaOk) {
            stampShaOk = false;
          }
        } catch {
          stampShaOk = false;
        }
      }
      if (overrideActive) {
        // Active override on disk requires matching overrideSha256 (and matching prHeadOid when present).
        if (!stampEntry || !stampEntry.overrideSha256 || stampEntry.overrideSha256 !== overrideShaCurrent) {
          stampShaOk = false;
        }
        if (
          stampEntry?.prHeadOid &&
          ovMeta?.for_pr_head_oid &&
          stampEntry.prHeadOid !== ovMeta.for_pr_head_oid
        ) {
          stampShaOk = false;
        }
      } else if (stampEntry?.overrideSha256) {
        // Stamped with a PR override that has since expired/been removed on disk -> rebuild required.
        stampShaOk = false;
      }
    }

    const hasInvalidRegex = patchesWithInvalidRegex.has(p.id);
    const stampedMatch = Boolean(stampEntry && stampCommitOk && stampShaOk && !hasInvalidRegex);
    return {
      p,
      stampEntry,
      overrideActive,
      overrideShaCurrent,
      stampShaOk,
      hasInvalidRegex,
      stampedMatch,
    };
  });

  const needsDesktopMain = enabled.some(
    (p) => (p.desktop_verify_needles?.length || 0) + (p.desktop_verify_regexes?.length || 0) > 0,
  );
  const desktopStampOk = !needsDesktopMain || Boolean(pkg.t3codeLocalDesktopMainPatched);

  const allStampedClean =
    fastMode &&
    enabled.length > 0 &&
    result.invalidRegexes.length === 0 &&
    desktopStampOk &&
    stampEvals.every((e) => e.stampedMatch);

  if (allStampedClean) {
    result.fastStampedSkip = true;
    for (const { p, stampEntry, overrideActive, overrideShaCurrent } of stampEvals) {
      const totalDesktopChecks =
        (p.desktop_verify_needles || []).length + (p.desktop_verify_regexes || []).length;
      const totalChecks =
        (p.verify_needles || []).length + (p.verify_regexes || []).length + totalDesktopChecks;
      result.checks[p.id] = {
        applied: true,
        stamped: true,
        bundleMatched: null,
        desktopMatched: null,
        staleLocalPatch: false,
        overrideActive,
        stampedPrHeadOid: stampEntry?.prHeadOid || null,
        stampedOverrideSha256: stampEntry?.overrideSha256 || null,
        overrideShaCurrent,
        matchedCount: 0,
        totalNeedles: totalChecks,
        missingNeedles: [],
        missingDesktopNeedles: [],
        matchedChunks: [],
      };
    }
  } else {
    const validServerRegexCount = [...serverRegexSpecs.values()].filter(Boolean).length;
    if (serverNeedles.size > 0 || validServerRegexCount > 0) {
      for (const targetPath of distFiles) {
        const txt = asar.extractFile(asarPath, targetPath).toString("utf8");
        for (const n of serverNeedles) {
          if (!serverNeedleHits.has(n) && txt.includes(n)) {
            serverNeedleHits.set(n, targetPath);
          }
        }
        for (const [pattern, re] of serverRegexSpecs) {
          if (re && !serverRegexHits.has(pattern) && re.test(txt)) {
            serverRegexHits.set(pattern, targetPath);
          }
        }
        if (
          serverNeedleHits.size === serverNeedles.size &&
          serverRegexHits.size === validServerRegexCount
        ) {
          break;
        }
      }
    }

    const validDesktopRegexCount = [...desktopRegexSpecs.values()].filter(Boolean).length;
    if (hasDesktopMain && (desktopNeedles.size > 0 || validDesktopRegexCount > 0)) {
      const desktopTxt = asar.extractFile(asarPath, desktopMainRel).toString("utf8");
      for (const n of desktopNeedles) {
        if (desktopTxt.includes(n)) {
          desktopNeedleHits.set(n, desktopMainRel);
        }
      }
      for (const [pattern, re] of desktopRegexSpecs) {
        if (re && re.test(desktopTxt)) {
          desktopRegexHits.set(pattern, desktopMainRel);
        }
      }
    }

    for (const {
      p,
      stampEntry,
      overrideActive,
      overrideShaCurrent,
      stampShaOk,
      hasInvalidRegex,
      stampedMatch,
    } of stampEvals) {
      const reqNeedles = p.verify_needles || [];
      const reqRegexes = p.verify_regexes || [];
      const reqDesktopNeedles = p.desktop_verify_needles || [];
      const reqDesktopRegexes = p.desktop_verify_regexes || [];
      const matchedNeedles = reqNeedles.filter((n) => serverNeedleHits.has(n));
      const missingNeedles = reqNeedles.filter((n) => !serverNeedleHits.has(n));
      const matchedRegexes = reqRegexes.filter((r) => serverRegexHits.has(r));
      const missingRegexes = reqRegexes.filter((r) => !serverRegexHits.has(r));
      const matchedDesktopNeedles = reqDesktopNeedles.filter((n) => desktopNeedleHits.has(n));
      const missingDesktopNeedles = reqDesktopNeedles.filter((n) => !desktopNeedleHits.has(n));
      const matchedDesktopRegexes = reqDesktopRegexes.filter((r) => desktopRegexHits.has(r));
      const missingDesktopRegexes = reqDesktopRegexes.filter((r) => !desktopRegexHits.has(r));
      const totalDesktopChecks = reqDesktopNeedles.length + reqDesktopRegexes.length;
      const totalChecks = reqNeedles.length + reqRegexes.length + totalDesktopChecks;
      const bundleMatch =
        !hasInvalidRegex &&
        totalChecks > 0 &&
        missingNeedles.length === 0 &&
        missingRegexes.length === 0 &&
        missingDesktopNeedles.length === 0 &&
        missingDesktopRegexes.length === 0;
      const desktopMatched =
        totalDesktopChecks > 0
          ? !hasInvalidRegex &&
            missingDesktopNeedles.length === 0 &&
            missingDesktopRegexes.length === 0
          : null;
      // Fail closed on missing/drifted patch or override SHA, or invalid manifest regex.
      const applied = !stampShaOk || hasInvalidRegex ? false : stampedMatch || bundleMatch;
      const matchedChunks = [
        ...new Set([
          ...matchedNeedles.map((n) => serverNeedleHits.get(n)),
          ...matchedRegexes.map((r) => serverRegexHits.get(r)),
          ...matchedDesktopNeedles.map((n) => desktopNeedleHits.get(n)),
          ...matchedDesktopRegexes.map((r) => desktopRegexHits.get(r)),
        ]),
      ].sort();
      result.checks[p.id] = {
        applied,
        stamped: stampedMatch,
        bundleMatched: bundleMatch,
        desktopMatched,
        staleLocalPatch: !stampShaOk,
        overrideActive,
        stampedPrHeadOid: stampEntry?.prHeadOid || null,
        stampedOverrideSha256: stampEntry?.overrideSha256 || null,
        overrideShaCurrent,
        matchedCount:
          matchedNeedles.length +
          matchedRegexes.length +
          matchedDesktopNeedles.length +
          matchedDesktopRegexes.length,
        totalNeedles: totalChecks,
        missingNeedles: [
          ...missingNeedles,
          ...missingRegexes.map((r) => `/${r}/`),
          ...missingDesktopNeedles.map((n) => `desktop:${n}`),
          ...missingDesktopRegexes.map((r) => `desktop:/${r}/`),
        ],
        missingDesktopNeedles: [
          ...missingDesktopNeedles,
          ...missingDesktopRegexes.map((r) => `/${r}/`),
        ],
        matchedChunks,
      };
    }
  }
}

console.log(JSON.stringify(result, null, 2));
