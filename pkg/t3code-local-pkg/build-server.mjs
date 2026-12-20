#!/usr/bin/env node
/**
 * Build apps/server/dist from a patched T3 Code worktree using the exact
 * public build-time constants (APP_VERSION, relay URL, Clerk publishable key,
 * CLI OAuth client ID, OTLP traces endpoint) embedded in an official app.asar.
 *
 * Usage:
 *   node build-server.mjs [--check] <official-app.asar> <patched-worktree-dir>
 */
import { spawnSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import {
  assertNoViteConfigDefineDrift,
  extractBuildConfigFromAsar,
  redactBuildConfig,
  scrubPublicConfigEnv,
  verifyBuiltServerDist,
} from "./extract-build-config.mjs";

const rawArgs = process.argv.slice(2);
const checkOnly = rawArgs.includes("--check");
const posArgs = rawArgs.filter((a) => a !== "--check");
const [origAsarArg, worktreeArg] = posArgs;

if (!origAsarArg || !worktreeArg) {
  console.error("Usage: node build-server.mjs [--check] <official-app.asar> <patched-worktree-dir>");
  process.exit(2);
}

const origAsarPath = path.resolve(origAsarArg);
const worktreeDir = path.resolve(worktreeArg);
const serverDir = path.join(worktreeDir, "apps", "server");
const vpBin = path.join(worktreeDir, "node_modules", ".bin", "vp");

const config = await extractBuildConfigFromAsar(origAsarPath, { worktreeDir });
const defineDrift = assertNoViteConfigDefineDrift(worktreeDir, { target: "server" });

for (const warning of config.warnings ?? []) {
  console.warn(`[build-server] WARNING: ${warning}`);
}
for (const warning of defineDrift.warnings ?? []) {
  console.warn(`[build-server] WARNING: ${warning}`);
}

if (!fs.existsSync(vpBin)) {
  throw new Error(`Missing vp binary at ${vpBin}`);
}

if (checkOnly) {
  console.log(
    JSON.stringify(
      {
        ok: true,
        target: "server",
        vpBin,
        config: redactBuildConfig(config),
        defineDrift,
      },
      null,
      2,
    ),
  );
  process.exit(0);
}

if (!config.otlpTracesUrl) {
  for (const envFile of [".env", ".env.local"]) {
    const candidate = path.join(worktreeDir, envFile);
    if (fs.existsSync(candidate)) {
      console.warn(
        `[build-server] Warning: ${candidate} exists in worktree; post-build verification will fail if it injects non-official OTLP constants.`,
      );
    }
  }
}

console.log(
  `Building apps/server for ${config.appVersion} (channel=${config.telemetryChannel}, relay=${config.relayUrl}, clerkKey=present, otlp=${Boolean(config.otlpTracesUrl)})`,
);

const cleanBaseEnv = scrubPublicConfigEnv(process.env);
const env = {
  ...cleanBaseEnv,
  NODE_OPTIONS: "--max-old-space-size=2048",
  APP_VERSION: config.appVersion,
  T3CODE_TELEMETRY_CHANNEL: config.telemetryChannel,
  T3CODE_RELAY_URL: config.relayUrl,
  T3CODE_CLERK_PUBLISHABLE_KEY: config.clerkPublishableKey,
  T3CODE_CLERK_CLI_OAUTH_CLIENT_ID: config.clerkCliOAuthClientId,
  ...(config.otlpTracesUrl ? { T3CODE_RELAY_CLIENT_OTLP_TRACES_URL: config.otlpTracesUrl } : {}),
  ...(config.otlpTracesDataset
    ? { T3CODE_RELAY_CLIENT_OTLP_TRACES_DATASET: config.otlpTracesDataset }
    : {}),
  ...(config.otlpTracesToken ? { T3CODE_RELAY_CLIENT_OTLP_TRACES_TOKEN: config.otlpTracesToken } : {}),
};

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

const res = inPatchServiceCgroup
  ? spawnSync(vpBin, ["pack"], { cwd: serverDir, env, stdio: "inherit" })
  : spawnSync(
      "systemd-run",
      ["--user", "--scope", "-p", "MemoryHigh=3G", "-p", "MemoryMax=4G", vpBin, "pack"],
      { cwd: serverDir, env, stdio: "inherit" },
    );

if (res.error) {
  throw new Error(`Failed to execute vp pack: ${res.error.message}`);
}
if (res.status !== 0) {
  process.exit(res.status ?? 1);
}

const distDir = path.join(serverDir, "dist");
const verified = verifyBuiltServerDist(distDir, config, {
  origEntrypoints: config.serverEntrypoints,
});
console.log(
  `Built and verified patched server bundle at ${distDir} (${verified.serverChunkCount} chunks, entrypoints=${verified.verifiedEntrypoints.join(", ")})`,
);
