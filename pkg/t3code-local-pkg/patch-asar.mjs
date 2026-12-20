#!/usr/bin/env node
/**
 * Rebuild an Electron app.asar (and app.asar.unpacked) by replacing only
 * apps/server/dist/* bundle files (keeping apps/server/dist/client/** and
 * every other archive entry & unpacked native binary intact), and optionally
 * replacing apps/desktop/dist-electron/main.cjs.
 *
 * Optional env:
 *   T3_LOCAL_PATCHES_META  JSON array/object stamped into app.asar/package.json
 *                          as `t3codeLocalPatches`.
 *
 * Usage:
 *   node patch-asar.mjs <orig-app.asar> <patched-server-dist-dir> <out-app.asar> [patched-desktop-main.cjs]
 */
import fs from "node:fs";
import path from "node:path";
import { Readable } from "node:stream";
import {
  collectServerBundlePathsFromHeader,
  getServerEntrypointsFromHeader,
  verifyServerDistImportGraph,
} from "./extract-build-config.mjs";
import { loadAsar } from "./resolve-asar.mjs";

const [, , origAsarArg, newServerDistArg, outAsarArg, desktopMainArg] = process.argv;
if (!origAsarArg || !newServerDistArg || !outAsarArg) {
  console.error(
    "Usage: node patch-asar.mjs <orig-app.asar> <patched-server-dist-dir> <out-app.asar> [patched-desktop-main.cjs]",
  );
  process.exit(2);
}

const origAsarPath = path.resolve(origAsarArg);
const newServerDistDir = path.resolve(newServerDistArg);
const outAsarPath = path.resolve(outAsarArg);

if (!fs.existsSync(origAsarPath) || !fs.statSync(origAsarPath).isFile()) {
  throw new Error(`Original app.asar not found: ${origAsarPath}`);
}
if (
  origAsarPath === outAsarPath ||
  (fs.existsSync(outAsarPath) && fs.realpathSync(origAsarPath) === fs.realpathSync(outAsarPath))
) {
  throw new Error(
    `Refusing to overwrite original app.asar in place (origAsarPath === outAsarPath: ${outAsarPath})`,
  );
}
if (!fs.existsSync(newServerDistDir) || !fs.statSync(newServerDistDir).isDirectory()) {
  throw new Error(`Patched server dist directory not found: ${newServerDistDir}`);
}

const desktopMainRaw = (desktopMainArg || process.env.T3_PATCHED_DESKTOP_MAIN || "").trim();
const desktopMainPath = desktopMainRaw ? path.resolve(desktopMainRaw) : "";
if (desktopMainPath) {
  if (!fs.existsSync(desktopMainPath) || !fs.statSync(desktopMainPath).isFile()) {
    throw new Error(`Patched desktop main bundle not found: ${desktopMainPath}`);
  }
  if (fs.statSync(desktopMainPath).size === 0) {
    throw new Error(`Patched desktop main bundle is empty: ${desktopMainPath}`);
  }
}

const asar = await loadAsar({
  extraSearchDirs: [path.resolve(newServerDistDir, "..", "..", "..")],
});

const patchesMetaRaw = process.env.T3_LOCAL_PATCHES_META;
const patchesMeta = patchesMetaRaw ? JSON.parse(patchesMetaRaw) : null;

const origUnpackedDir = `${origAsarPath}.unpacked`;
const { header, headerSize } = asar.getRawHeader(origAsarPath);
if (!header.files?.apps?.files?.server?.files?.dist) {
  throw new Error("Original app.asar is missing apps/server/dist");
}
if (
  desktopMainPath &&
  !header.files?.apps?.files?.desktop?.files?.["dist-electron"]?.files?.["main.cjs"]
) {
  throw new Error("Original app.asar is missing apps/desktop/dist-electron/main.cjs");
}
const dataStart = 8 + headerSize;

const origServerEntrypoints = getServerEntrypointsFromHeader(header);
const requiredEntrypoints = [...new Set(["bin.mjs", ...origServerEntrypoints])].sort();

const SERVER_JS_RE = /\.[mc]?js$/;
const origServerNonJsAssets = [];

function inspectReplacedSubtree(node, relPath) {
  if (node.unpacked) {
    throw new Error(
      `Refusing to replace unpacked entry inside ${relPath}; update patch-asar.mjs to preserve unpacked assets.`,
    );
  }
  if (node.files) {
    for (const [name, child] of Object.entries(node.files)) {
      inspectReplacedSubtree(child, `${relPath}/${name}`);
    }
    return;
  }
  if (
    relPath.startsWith("apps/server/dist/") &&
    !SERVER_JS_RE.test(relPath) &&
    !relPath.endsWith(".map")
  ) {
    origServerNonJsAssets.push(relPath);
  }
}

const streams = [];
let origUnpackedCount = 0;

function isReplacedBundlePath(relPath) {
  if (desktopMainPath && relPath === "apps/desktop/dist-electron/main.cjs") {
    return true;
  }
  if (!relPath.startsWith("apps/server/dist/")) return false;
  const rest = relPath.slice("apps/server/dist/".length);
  if (rest === "client" || rest.startsWith("client/")) return false;
  return true;
}

function walkOriginal(node, relPath, parentUnpacked = false) {
  if (relPath && isReplacedBundlePath(relPath)) {
    inspectReplacedSubtree(node, relPath);
    return;
  }
  const unpacked = Boolean(node.unpacked || parentUnpacked);
  if (node.files) {
    if (relPath) {
      streams.push({
        path: relPath,
        type: "directory",
        unpacked,
      });
    }
    for (const [name, child] of Object.entries(node.files)) {
      walkOriginal(child, relPath ? `${relPath}/${name}` : name, unpacked);
    }
    return;
  }
  if (node.link) {
    if (unpacked) {
      origUnpackedCount += 1;
    }
    const relLinkTarget = path.posix.relative(path.posix.dirname(relPath), node.link);
    streams.push({
      path: relPath,
      type: "link",
      symlink: relLinkTarget,
      unpacked,
      stat: { mode: 0o120777, size: 0 },
      streamGenerator: () => Readable.from([]),
    });
    return;
  }
  if (unpacked) {
    origUnpackedCount += 1;
    const diskPath = path.join(origUnpackedDir, relPath);
    if (!fs.existsSync(diskPath)) {
      throw new Error(`Missing unpacked native asset from original app.asar: ${diskPath}`);
    }
    const stat = fs.statSync(diskPath);
    streams.push({
      path: relPath,
      type: "file",
      unpacked: true,
      stat,
      streamGenerator: () => fs.createReadStream(diskPath),
    });
    return;
  }
  if (relPath === "package.json") {
    const origPkg = JSON.parse(asar.extractFile(origAsarPath, "package.json").toString("utf8"));
    const needsRewrite =
      patchesMeta !== null ||
      Boolean(desktopMainPath) ||
      Object.hasOwn(origPkg, "t3codeLocalPatches") ||
      Object.hasOwn(origPkg, "t3codeLocalDesktopMainPatched");
    if (needsRewrite) {
      const builtForCommit = origPkg.t3codeCommitHash || null;
      const builtForVersion = origPkg.buildVersion || origPkg.version || null;
      if (patchesMeta !== null) {
        origPkg.t3codeLocalPatches = Array.isArray(patchesMeta)
          ? patchesMeta.map((entry) => ({
              ...entry,
              builtForCommit: entry.builtForCommit ?? builtForCommit,
              builtForVersion: entry.builtForVersion ?? builtForVersion,
            }))
          : patchesMeta;
      } else {
        delete origPkg.t3codeLocalPatches;
      }
      if (desktopMainPath) {
        origPkg.t3codeLocalDesktopMainPatched = true;
      } else {
        delete origPkg.t3codeLocalDesktopMainPatched;
      }
      const buf = Buffer.from(JSON.stringify(origPkg, null, 2) + "\n", "utf8");
      streams.push({
        path: relPath,
        type: "file",
        unpacked: false,
        stat: { mode: 0o100644, size: buf.length },
        streamGenerator: () => Readable.from([buf]),
      });
      return;
    }
  }
  const offset = BigInt(node.offset);
  const size = Number(node.size);
  const start = Number(BigInt(dataStart) + offset);
  const mode = node.executable ? 0o100755 : 0o100644;
  streams.push({
    path: relPath,
    type: "file",
    unpacked: false,
    stat: { mode, size },
    streamGenerator: () => {
      if (size === 0) return Readable.from([]);
      return fs.createReadStream(origAsarPath, { start, end: start + size - 1 });
    },
  });
}

walkOriginal(header, "");

let insertedServerFiles = 0;
const insertedServerRelPaths = new Set();
function walkNewServerDist(dir, relPrefix) {
  const entries = fs
    .readdirSync(dir, { withFileTypes: true })
    .sort((a, b) => a.name.localeCompare(b.name));
  for (const entry of entries) {
    if (relPrefix === "apps/server/dist" && entry.name === "client") continue;
    if (entry.name.endsWith(".map")) continue;
    const fullPath = path.join(dir, entry.name);
    const relPath = `${relPrefix}/${entry.name}`;
    if (entry.isDirectory()) {
      streams.push({ path: relPath, type: "directory", unpacked: false });
      walkNewServerDist(fullPath, relPath);
    } else if (entry.isFile()) {
      const stat = fs.statSync(fullPath);
      insertedServerFiles += 1;
      insertedServerRelPaths.add(relPath);
      streams.push({
        path: relPath,
        type: "file",
        unpacked: false,
        stat,
        streamGenerator: () => fs.createReadStream(fullPath),
      });
    }
  }
}

walkNewServerDist(newServerDistDir, "apps/server/dist");

if (insertedServerFiles === 0) {
  throw new Error(`No server dist files found under ${newServerDistDir}`);
}

const droppedAssets = origServerNonJsAssets.filter((relPath) => !insertedServerRelPaths.has(relPath));
if (droppedAssets.length > 0) {
  throw new Error(
    `Original app.asar contains non-JS asset(s) under apps/server/dist missing from patched server dist: ${droppedAssets.join(", ")}`,
  );
}

if (desktopMainPath) {
  const desktopStat = fs.statSync(desktopMainPath);
  streams.push({
    path: "apps/desktop/dist-electron/main.cjs",
    type: "file",
    unpacked: false,
    stat: { mode: 0o100644, size: desktopStat.size },
    streamGenerator: () => fs.createReadStream(desktopMainPath),
  });
}

if (fs.existsSync(outAsarPath)) fs.rmSync(outAsarPath, { force: true });
if (fs.existsSync(`${outAsarPath}.unpacked`)) {
  fs.rmSync(`${outAsarPath}.unpacked`, { recursive: true, force: true });
}

await asar.createPackageFromStreams(outAsarPath, streams);

const outHeader = asar.getRawHeader(outAsarPath).header;
let outUnpackedCount = 0;
function countUnpacked(node) {
  if (node.files) {
    for (const child of Object.values(node.files)) countUnpacked(child);
  } else if (node.unpacked) {
    outUnpackedCount += 1;
  }
}
countUnpacked(outHeader);
if (outUnpackedCount !== origUnpackedCount) {
  throw new Error(
    `Unpacked count mismatch: expected ${origUnpackedCount}, got ${outUnpackedCount}`,
  );
}

const outServerDistFiles = outHeader.files?.apps?.files?.server?.files?.dist?.files ?? {};
const missingEntrypoints = requiredEntrypoints.filter(
  (name) => !outServerDistFiles[name] || Number(outServerDistFiles[name].size) === 0,
);
const hasClient = Boolean(outServerDistFiles.client?.files?.["index.html"]);
const hasDesktopMain =
  !desktopMainPath ||
  Boolean(
    outHeader.files?.apps?.files?.desktop?.files?.["dist-electron"]?.files?.["main.cjs"] &&
      Number(outHeader.files.apps.files.desktop.files["dist-electron"].files["main.cjs"].size) > 0,
  );
if (missingEntrypoints.length > 0 || !hasClient || !hasDesktopMain) {
  throw new Error(
    `Sanity check failed: missingEntrypoints=[${missingEntrypoints.join(", ")}], hasClient=${hasClient}, hasDesktopMain=${hasDesktopMain}`,
  );
}

// Verify full transitive relative `.mjs`/`.js`/`.cjs` import/export graph across ALL server chunks in outHeader
const outServerBundlePaths = collectServerBundlePathsFromHeader(outHeader);
const outServerChunks = outServerBundlePaths.map((relPath) => ({
  relPath,
  text: asar.extractFile(outAsarPath, relPath).toString("utf8"),
}));
const brokenImports = verifyServerDistImportGraph(outServerChunks, {
  rootPrefix: "apps/server/dist",
});
if (brokenImports.length > 0) {
  throw new Error(`Patched app.asar has broken server chunk import(s): ${brokenImports.join(", ")}`);
}

console.log(
  `Patched ${outAsarPath}: ${insertedServerFiles} server dist files inserted (entrypoints=${requiredEntrypoints.join(", ")})${desktopMainPath ? ", desktop main.cjs replaced" : ""}, ${outUnpackedCount} unpacked native entries preserved, client UI intact.`,
);
