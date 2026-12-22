#!/usr/bin/env node
/**
 * Build apps/desktop/dist-electron/main.cjs (pack entry 0 only) from a patched
 * T3 Code worktree using the exact public Clerk/Connect constants embedded in
 * an official app.asar, without rebuilding preloads, Tailwind CSS, or workers.
 *
 * Usage:
 *   node build-desktop-main.mjs [--check] [--worker] <official-app.asar> <patched-worktree-dir>
 */
import { spawnSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { pathToFileURL } from "node:url";
import {
  assertNoViteConfigDefineDrift,
  extractBuildConfigFromAsar,
  PUBLIC_CONFIG_ENV_KEYS_TO_SCRUB,
  redactBuildConfig,
  scrubPublicConfigEnv,
  stripJsComments,
  UNRESOLVED_DEFINE_RE,
} from "./extract-build-config.mjs";
import { loadAsar } from "./resolve-asar.mjs";

const rawArgs = process.argv.slice(2);
const checkOnly = rawArgs.includes("--check");
const isWorker = rawArgs.includes("--worker");
const posArgs = rawArgs.filter((a) => a !== "--check" && a !== "--worker");
const [origAsarArg, worktreeArg] = posArgs;

if (!origAsarArg || !worktreeArg) {
  console.error(
    "Usage: node build-desktop-main.mjs [--check] [--worker] <official-app.asar> <patched-worktree-dir>",
  );
  process.exit(2);
}

const origAsarPath = path.resolve(origAsarArg);
const worktreeDir = path.resolve(worktreeArg);
const desktopDir = path.join(worktreeDir, "apps", "desktop");

function resolveVpPackEntry(rootDir) {
  const candidates = [
    path.join(rootDir, "apps", "desktop", "node_modules", "vite-plus", "dist", "pack.js"),
    path.join(rootDir, "node_modules", "vite-plus", "dist", "pack.js"),
  ];
  for (const candidate of candidates) {
    if (fs.existsSync(candidate) && fs.statSync(candidate).isFile()) {
      return candidate;
    }
  }
  throw new Error(`Missing vite-plus pack runtime; checked: ${candidates.join(", ")}`);
}

function collectRelativeRequires(source) {
  const found = new Set();
  const re = /\brequire\(\s*([`'"])(\.\/[^`'"]+)\1\s*\)/g;
  let m;
  while ((m = re.exec(source)) !== null) {
    found.add(m[2]);
  }
  return found;
}

const config = await extractBuildConfigFromAsar(origAsarPath, { worktreeDir });
if (!config.hasDesktopMain) {
  throw new Error("Official app.asar is missing apps/desktop/dist-electron/main.cjs");
}
const defineDrift = assertNoViteConfigDefineDrift(worktreeDir, { target: "desktop" });

for (const warning of config.warnings ?? []) {
  console.warn(`[build-desktop-main] WARNING: ${warning}`);
}
for (const warning of defineDrift.warnings ?? []) {
  console.warn(`[build-desktop-main] WARNING: ${warning}`);
}

const vpPackEntry = resolveVpPackEntry(worktreeDir);
const desktopVitePath = path.join(desktopDir, "vite.config.ts");

const connectConfig =
  config.clerkPublishableKey && config.clerkJwtTemplate && config.relayUrl
    ? {
        clerkPublishableKey: config.clerkPublishableKey,
        clerkJwtTemplate: config.clerkJwtTemplate,
        relayUrl: config.relayUrl,
      }
    : null;
const preloadConnectStatus = config.provenance?.clerkJwtTemplate?.status ?? null;
if (
  connectConfig === null &&
  config.hasDesktopPreload &&
  preloadConnectStatus !== "explicit-null"
) {
  console.warn(
    `[build-desktop-main] WARNING: Desktop preload.cjs connectConfig was not extracted (status=${preloadConnectStatus ?? "unknown"}); building with __T3CODE_BUILD_CONNECT_CONFIG__=null`,
  );
}

if (checkOnly) {
  const strippedVite = stripJsComments(fs.readFileSync(desktopVitePath, "utf8"));
  if (!/["'`]src\/main\.ts["'`]/.test(strippedVite)) {
    throw new Error(`Could not locate src/main.ts entry in ${desktopVitePath}`);
  }
  console.log(
    JSON.stringify(
      {
        ok: true,
        target: "desktop-main",
        vpPackEntry,
        connectConfigConfigured: Boolean(connectConfig),
        preloadConnectConfigStatus: preloadConnectStatus,
        config: redactBuildConfig(config),
        defineDrift,
      },
      null,
      2,
    ),
  );
  process.exit(0);
}

let inPatchServiceCgroup = process.env.T3_SKIP_SYSTEMD_RUN === "1";
if (!inPatchServiceCgroup) {
  try {
    const cgroupTxt = fs.readFileSync("/proc/self/cgroup", "utf8");
    inPatchServiceCgroup =
      cgroupTxt.includes("t3-local-patches.service") ||
      cgroupTxt.includes("t3-patches-autofix.service");
  } catch {
    inPatchServiceCgroup = false;
  }
}

const workerEnv = {
  ...scrubPublicConfigEnv(process.env),
  NODE_OPTIONS: "--max-old-space-size=2048",
  T3CODE_CLERK_PUBLISHABLE_KEY: config.clerkPublishableKey,
  T3CODE_RELAY_URL: config.relayUrl,
  ...(config.clerkJwtTemplate ? { T3CODE_CLERK_JWT_TEMPLATE: config.clerkJwtTemplate } : {}),
};

if (!isWorker && !inPatchServiceCgroup) {
  const res = spawnSync(
    "systemd-run",
    [
      "--user",
      "--scope",
      "-p",
      "MemoryHigh=3G",
      "-p",
      "MemoryMax=4G",
      process.execPath,
      path.resolve(import.meta.dirname, "build-desktop-main.mjs"),
      "--worker",
      origAsarPath,
      worktreeDir,
    ],
    { env: workerEnv, stdio: "inherit" },
  );
  if (res.error) {
    throw new Error(`Failed to execute systemd-run worker: ${res.error.message}`);
  }
  process.exit(res.status ?? 1);
}

const asar = await loadAsar({ worktreeDir });
const origMainTxt = asar
  .extractFile(origAsarPath, "apps/desktop/dist-electron/main.cjs")
  .toString("utf8");

// Scrub leaked host aliases and set official public constants BEFORE importing vite.config.ts.
for (const key of PUBLIC_CONFIG_ENV_KEYS_TO_SCRUB) {
  delete process.env[key];
}
process.env.T3CODE_CLERK_PUBLISHABLE_KEY = config.clerkPublishableKey;
process.env.T3CODE_RELAY_URL = config.relayUrl;
if (config.clerkJwtTemplate) {
  process.env.T3CODE_CLERK_JWT_TEMPLATE = config.clerkJwtTemplate;
}

process.chdir(desktopDir);

const [{ build }, desktopConfigModule] = await Promise.all([
  import(pathToFileURL(vpPackEntry).href),
  import(pathToFileURL(desktopVitePath).href),
]);

const packEntries = desktopConfigModule.default?.pack;
const mainPack = Array.isArray(packEntries)
  ? packEntries.find((entry) => Array.isArray(entry.entry) && entry.entry.includes("src/main.ts"))
  : null;
if (!mainPack) {
  throw new Error("Could not find src/main.ts pack entry in apps/desktop/vite.config.ts");
}

const mainCjsPath = path.join(desktopDir, "dist-electron", "main.cjs");
fs.rmSync(mainCjsPath, { force: true });

console.log(
  `Building apps/desktop/dist-electron/main.cjs from ${worktreeDir} (clerkKey=present, connectConfig=${Boolean(connectConfig)})`,
);
await build({
  ...mainPack,
  config: false,
  cwd: desktopDir,
  outDir: "dist-electron",
  clean: false,
  sourcemap: false,
  onSuccess: undefined,
  define: {
    ...(mainPack.define ?? {}),
    __T3CODE_BUILD_CLERK_PUBLISHABLE_KEY__: JSON.stringify(config.clerkPublishableKey),
    __T3CODE_BUILD_CONNECT_CONFIG__: JSON.stringify(connectConfig),
  },
});

if (!fs.existsSync(mainCjsPath) || fs.statSync(mainCjsPath).size === 0) {
  throw new Error(`Expected non-empty ${mainCjsPath} after vite-plus/pack build`);
}

const syntaxCheck = spawnSync(process.execPath, ["--check", mainCjsPath], {
  encoding: "utf8",
});
if (syntaxCheck.error) {
  throw new Error(`main.cjs syntax check failed to run: ${syntaxCheck.error.message}`);
}
if (syntaxCheck.status !== 0) {
  throw new Error(`main.cjs syntax check failed:\n${syntaxCheck.stderr || syntaxCheck.stdout}`);
}

const builtTxt = fs.readFileSync(mainCjsPath, "utf8");
if (!builtTxt.includes(config.clerkPublishableKey)) {
  throw new Error(`Built ${mainCjsPath} is missing Clerk publishable key`);
}
if (
  connectConfig &&
  origMainTxt.includes(connectConfig.clerkJwtTemplate) &&
  !builtTxt.includes(connectConfig.clerkJwtTemplate)
) {
  throw new Error(`Built ${mainCjsPath} is missing expected connectConfig clerkJwtTemplate`);
}

const leakedDefines = builtTxt.match(
  new RegExp(UNRESOLVED_DEFINE_RE.source, UNRESOLVED_DEFINE_RE.flags),
);
if (leakedDefines) {
  throw new Error(
    `Built ${mainCjsPath} contains unresolved build define(s): ${[...new Set(leakedDefines)].join(", ")}`,
  );
}

const origRelRequires = collectRelativeRequires(origMainTxt);
const builtRelRequires = collectRelativeRequires(builtTxt);
const unexpectedRelRequires = [...builtRelRequires].filter((spec) => !origRelRequires.has(spec));
if (unexpectedRelRequires.length > 0) {
  throw new Error(
    `Built ${mainCjsPath} introduced unexpected relative chunk require(s): ${unexpectedRelRequires.join(", ")}`,
  );
}

console.log(`Built and verified patched desktop main bundle at ${mainCjsPath}`);
