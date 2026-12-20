import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { pathToFileURL } from "node:url";

const FALLBACK_PNPM_DIRS = [
  path.join(os.homedir(), "dev", "t3code", "node_modules", ".pnpm"),
  path.join(os.homedir(), "dev", "t3code-patched-nightly", "node_modules", ".pnpm"),
  // Preserve host paths when running inside bwrap where $HOME is an isolated tmpfs.
  "/home/frontstreet/dev/t3code/node_modules/.pnpm",
  "/home/frontstreet/dev/t3code-patched-nightly/node_modules/.pnpm",
];

const cachedModules = new Map();

function expandToPnpmCandidates(dir) {
  if (!dir || typeof dir !== "string") return [];
  const trimmed = dir.trim();
  if (!trimmed) return [];
  const resolved = path.resolve(trimmed);
  if (path.basename(resolved) === ".pnpm") {
    return [resolved];
  }
  return [path.join(resolved, "node_modules", ".pnpm"), resolved];
}

function extractOptionCandidates(options) {
  const candidates = [];
  if (typeof options === "string") {
    candidates.push(options);
  } else if (Array.isArray(options)) {
    for (const item of options) candidates.push(item);
  } else if (options && typeof options === "object") {
    if (options.worktreeDir) candidates.push(options.worktreeDir);
    if (Array.isArray(options.extraSearchDirs)) {
      for (const item of options.extraSearchDirs) candidates.push(item);
    }
  }
  return candidates;
}

function collectCandidatePnpmDirs(options) {
  const dirs = [];
  const seen = new Set();
  const add = (candidate) => {
    for (const expanded of expandToPnpmCandidates(candidate)) {
      if (!seen.has(expanded)) {
        seen.add(expanded);
        dirs.push(expanded);
      }
    }
  };

  if (process.env.T3_ASAR_PNPM_DIR) {
    for (const part of process.env.T3_ASAR_PNPM_DIR.split(path.delimiter)) {
      add(part);
    }
  }

  for (const candidate of extractOptionCandidates(options)) {
    add(candidate);
  }

  for (const fallback of FALLBACK_PNPM_DIRS) {
    add(fallback);
  }
  return dirs;
}

function resolveAsarPackageEntry(pkgDir) {
  const candidates = [];
  const pkgJsonPath = path.join(pkgDir, "package.json");
  if (fs.existsSync(pkgJsonPath)) {
    try {
      const pkg = JSON.parse(fs.readFileSync(pkgJsonPath, "utf8"));
      const rootExport =
        pkg.exports && typeof pkg.exports === "object" && !Array.isArray(pkg.exports)
          ? pkg.exports["."] ?? pkg.exports
          : pkg.exports;
      if (typeof rootExport === "string") {
        candidates.push(rootExport);
      } else if (rootExport && typeof rootExport === "object") {
        for (const key of ["import", "default", "node", "require"]) {
          if (typeof rootExport[key] === "string") {
            candidates.push(rootExport[key]);
          }
        }
      }
      if (typeof pkg.module === "string") candidates.push(pkg.module);
      if (typeof pkg.main === "string") candidates.push(pkg.main);
    } catch {
      // Fall back to known layout below.
    }
  }
  candidates.push("lib/asar.js", "dist/asar.js", "index.js");

  for (const rel of candidates) {
    const abs = path.resolve(pkgDir, rel);
    if (fs.existsSync(abs) && fs.statSync(abs).isFile()) {
      return abs;
    }
  }
  return null;
}

/**
 * Dynamically resolve `@electron/asar` from a local pnpm store so upstream
 * `@electron/asar` bumps or layout changes never break patch inspection or repacking.
 *
 * @param {string | string[] | { worktreeDir?: string, extraSearchDirs?: string[] }} [options]
 */
export async function loadAsar(options) {
  const candidatePnpmDirs = collectCandidatePnpmDirs(options);
  for (const pnpmDir of candidatePnpmDirs) {
    if (!fs.existsSync(pnpmDir)) continue;
    let dirEntries;
    try {
      dirEntries = fs.readdirSync(pnpmDir);
    } catch {
      continue;
    }
    const entries = dirEntries
      .filter((name) => name.startsWith("@electron+asar@"))
      .sort((a, b) => b.localeCompare(a, undefined, { numeric: true }));
    for (const entry of entries) {
      const pkgDir = path.join(pnpmDir, entry, "node_modules", "@electron", "asar");
      const entryFile = resolveAsarPackageEntry(pkgDir);
      if (!entryFile) continue;
      if (cachedModules.has(entryFile)) {
        return cachedModules.get(entryFile);
      }
      const mod = await import(pathToFileURL(entryFile).href);
      const api = typeof mod.extractFile === "function" ? mod : mod.default ?? mod;
      cachedModules.set(entryFile, api);
      return api;
    }
  }
  throw new Error(
    `Could not locate @electron/asar under any candidate store: ${candidatePnpmDirs.join(", ")}`,
  );
}

function collectOptionRootDirs(options) {
  const roots = new Set();
  for (const candidate of extractOptionCandidates(options)) {
    if (!candidate || typeof candidate !== "string") continue;
    const trimmed = candidate.trim();
    if (trimmed) roots.add(path.resolve(trimmed));
  }
  return roots;
}

async function importCachedTypeScript(entryFile) {
  if (cachedModules.has(entryFile)) {
    return cachedModules.get(entryFile);
  }
  const mod = await import(pathToFileURL(entryFile).href);
  const api = mod.default ?? mod;
  cachedModules.set(entryFile, api);
  return api;
}

/**
 * Dynamically resolve the TypeScript compiler API from a local pnpm store (or
 * an explicit root directory's `node_modules/typescript`) so compiler loading
 * stays decoupled from specific pnpm version hashes.
 *
 * @param {string | string[] | { worktreeDir?: string, extraSearchDirs?: string[] }} [options]
 */
export async function loadTypeScript(options) {
  const candidatePnpmDirs = collectCandidatePnpmDirs(options);
  const optionRoots = collectOptionRootDirs(options);
  const checkedDirectRoots = new Set();

  const tryDirectRoot = async (rootDir) => {
    if (!rootDir || !optionRoots.has(rootDir) || checkedDirectRoots.has(rootDir)) {
      return null;
    }
    checkedDirectRoots.add(rootDir);
    const directEntry = path.join(rootDir, "node_modules", "typescript", "lib", "typescript.js");
    if (fs.existsSync(directEntry) && fs.statSync(directEntry).isFile()) {
      return importCachedTypeScript(directEntry);
    }
    return null;
  };

  for (const pnpmDir of candidatePnpmDirs) {
    const directRoot =
      path.basename(pnpmDir) === ".pnpm" && path.basename(path.dirname(pnpmDir)) === "node_modules"
        ? path.dirname(path.dirname(pnpmDir))
        : pnpmDir;
    const directApi = await tryDirectRoot(directRoot);
    if (directApi) return directApi;

    if (!fs.existsSync(pnpmDir)) continue;
    let dirEntries;
    try {
      dirEntries = fs.readdirSync(pnpmDir);
    } catch {
      continue;
    }
    const entries = dirEntries
      .filter((name) => name.startsWith("typescript@"))
      .sort((a, b) => b.localeCompare(a, undefined, { numeric: true }));
    for (const entry of entries) {
      const entryFile = path.join(pnpmDir, entry, "node_modules", "typescript", "lib", "typescript.js");
      if (!fs.existsSync(entryFile) || !fs.statSync(entryFile).isFile()) continue;
      return importCachedTypeScript(entryFile);
    }
  }

  for (const rootDir of optionRoots) {
    const directApi = await tryDirectRoot(rootDir);
    if (directApi) return directApi;
  }

  throw new Error(
    `Could not locate typescript compiler API under any candidate store: ${candidatePnpmDirs.join(", ")}`,
  );
}
