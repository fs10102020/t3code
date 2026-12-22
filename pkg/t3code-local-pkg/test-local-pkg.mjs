#!/usr/bin/env node
/**
 * Offline, bwrap-safe test suite for ~/dev/t3code-local-pkg/*.mjs.
 * Uses Node's built-in `node:test` + `node:assert/strict` (zero external deps,
 * zero heavy builds).
 *
 * Usage:
 *   node test-local-pkg.mjs
 *   node --test test-local-pkg.mjs
 */
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { Readable } from "node:stream";
import { describe, it } from "node:test";
import { fileURLToPath } from "node:url";

import {
  checkViteConfigDefineDrift,
  extractBuildConfigFromAsar,
  extractBuildConfigFromServerChunks,
  extractRelativeChunkImports,
  getServerEntrypointsFromHeader,
  isHashedChunkFilename,
  KNOWN_DESKTOP_DEFINE_KEYS,
  KNOWN_SERVER_DEFINE_KEYS,
  KNOWN_SERVER_SOURCE_DEFINE_KEYS,
  redactBuildConfig,
  scanViteConfigDefineSource,
  scrubPublicConfigEnv,
  stripJsComments,
  tokenizeJs,
  UNRESOLVED_DEFINE_RE,
  verifyBuiltServerDist,
  verifyServerDistImportGraph,
} from "./extract-build-config.mjs";
import { loadAsar, loadTypeScript } from "./resolve-asar.mjs";

const PKG_DIR = path.dirname(fileURLToPath(import.meta.url));
const EXTRACT_SCRIPT = path.join(PKG_DIR, "extract-build-config.mjs");
const BUILD_SERVER_SCRIPT = path.join(PKG_DIR, "build-server.mjs");
const BUILD_DESKTOP_SCRIPT = path.join(PKG_DIR, "build-desktop-main.mjs");
const PATCH_ASAR_SCRIPT = path.join(PKG_DIR, "patch-asar.mjs");
const INSPECT_ASAR_SCRIPT = path.join(PKG_DIR, "inspect-asar-patches.mjs");
const VITEST_DESKTOP_CFG = path.join(PKG_DIR, "vitest-desktop-node.config.mjs");

const HAS_EXPLICIT_TEST_OFFICIAL_ASAR = Object.hasOwn(process.env, "T3_TEST_OFFICIAL_ASAR");
const EXPLICIT_TEST_OFFICIAL_ASAR = HAS_EXPLICIT_TEST_OFFICIAL_ASAR
  ? String(process.env.T3_TEST_OFFICIAL_ASAR ?? "").trim()
  : null;
const INSTALLED_ASAR =
  EXPLICIT_TEST_OFFICIAL_ASAR !== null
    ? EXPLICIT_TEST_OFFICIAL_ASAR
    : "/opt/t3code-nightly-bin/resources/app.asar";
const HAS_EXPLICIT_TEST_WORKTREE_DIR = Object.hasOwn(process.env, "T3_TEST_WORKTREE_DIR");
const EXPLICIT_TEST_WORKTREE_DIR = HAS_EXPLICIT_TEST_WORKTREE_DIR
  ? String(process.env.T3_TEST_WORKTREE_DIR ?? "").trim()
  : null;
const PATCHED_WORKTREE =
  EXPLICIT_TEST_WORKTREE_DIR !== null
    ? EXPLICIT_TEST_WORKTREE_DIR
    : "/home/frontstreet/dev/t3code-patched-nightly";

function buildKnownServerDefineProps(overrides = {}) {
  return [...KNOWN_SERVER_DEFINE_KEYS]
    .map((key) => {
      const valueExpr = Object.hasOwn(overrides, key)
        ? overrides[key]
        : key === "__T3CODE_BUILD_CHANNEL__" || key === "__T3CODE_TELEMETRY_CHANNEL__"
          ? 'JSON.stringify("nightly")'
          : 'JSON.stringify("")';
      return `${key}: ${valueExpr},`;
    })
    .join("\n");
}

function buildKnownServerDefinesExport(overrides = {}) {
  return `export default {\n  pack: {\n    define: {\n${buildKnownServerDefineProps(overrides)}\n    },\n  },\n};`;
}

function hasValidWorktreeFiles(dir) {
  return (
    Boolean(dir) &&
    fs.existsSync(dir) &&
    fs.existsSync(path.join(dir, "apps/server/vite.config.ts")) &&
    fs.existsSync(path.join(dir, "apps/desktop/vite.config.ts"))
  );
}

function resolveRealRepoDir(
  t = null,
  {
    explicitDir = EXPLICIT_TEST_WORKTREE_DIR,
    defaultCandidates = [PATCHED_WORKTREE, "/home/frontstreet/dev/t3code"],
  } = {},
) {
  if (explicitDir !== null && explicitDir !== undefined) {
    const trimmed = String(explicitDir).trim();
    if (!trimmed || !hasValidWorktreeFiles(trimmed)) {
      throw new Error(
        `Explicit T3_TEST_WORKTREE_DIR (${trimmed || "<blank>"}) is missing apps/server/vite.config.ts or apps/desktop/vite.config.ts`,
      );
    }
    return trimmed;
  }
  for (const dir of defaultCandidates) {
    if (hasValidWorktreeFiles(dir)) {
      return dir;
    }
  }
  if (t && typeof t.diagnostic === "function") {
    t.diagnostic(
      `Skipping live vite.config.ts check: none of [${defaultCandidates.join(", ")}] contains apps/{server,desktop}/vite.config.ts`,
    );
  }
  return null;
}

// Synthetic but structurally valid fixtures (base64("clerk.example.test$") = "Y2xlcmsuZXhhbXBsZS50ZXN0JA==")
const FAKE_RELAY_URL = "https://relay.example.test";
const FAKE_CLERK_KEY = "pk_live_Y2xlcmsuZXhhbXBsZS50ZXN0JA==";
const FAKE_CLERK_CLIENT_ID = "cliClient1234567";
const FAKE_CLERK_JWT_TEMPLATE = "t3-relay-test";
const FAKE_OTLP_URL = "https://otlp.example.test/v1/traces";
const FAKE_OTLP_DATASET = "t3-relay-traces-test";
const FAKE_OTLP_TOKEN = "synthetic-otlp-token-do-not-leak-987654";

const FAKE_DESKTOP_MAIN = `
function resolveDesktopClerkFrontendApiHostname(k) { return k; }
const desktopClerkFrontendApiHostname = resolveDesktopClerkFrontendApiHostname("${FAKE_CLERK_KEY}");
`;

const FAKE_DESKTOP_PRELOAD = `
electron.contextBridge.exposeInMainWorld("desktopBridge", {
  connectConfig: {
    "clerkPublishableKey": "${FAKE_CLERK_KEY}",
    "clerkJwtTemplate": "${FAKE_CLERK_JWT_TEMPLATE}",
    "relayUrl": "${FAKE_RELAY_URL}"
  }
});
`;

const FAKE_SERVER_REDACT_CHUNK = {
  relPath: "apps/server/dist/server-D-URXPfl.mjs",
  text: `const Jle=/\\b(?:sk-|sk_live_|pk_live_|rk_live_)[A-Za-z0-9_-]{8,}/gu; const r=process.env.T3CODE_RELAY_URL;`,
};

function withTempDir(fn) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "t3-local-pkg-test-"));
  try {
    return fn(dir);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

async function withTempDirAsync(fn) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "t3-local-pkg-test-"));
  try {
    return await fn(dir);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

function sha256Text(text) {
  return crypto.createHash("sha256").update(text, "utf8").digest("hex");
}

function runNode(scriptPath, args, env = {}) {
  return spawnSync(process.execPath, [scriptPath, ...args], {
    encoding: "utf8",
    env: { ...process.env, ...env },
    timeout: 60_000,
  });
}

async function createSyntheticAsar(
  asarPath,
  {
    packageJson,
    serverFiles,
    clientFiles = { "index.html": "<html><body>client</body></html>" },
    desktopMain = FAKE_DESKTOP_MAIN,
    desktopPreload = FAKE_DESKTOP_PRELOAD,
    unpackedFiles = { "node_modules/native/addon.node": "ELF-FAKE-NATIVE" },
    extraFiles = {},
    symlinks = [],
    extraServerUnpacked = null,
  },
) {
  const asar = await loadAsar({ worktreeDir: PATCHED_WORKTREE });
  const streams = [];
  const addedDirs = new Set();
  const ensureDir = (relFilePath, unpacked = false) => {
    const parts = relFilePath.split("/").slice(0, -1);
    let curr = "";
    for (const part of parts) {
      curr = curr ? `${curr}/${part}` : part;
      if (!addedDirs.has(curr)) {
        addedDirs.add(curr);
        streams.push({ path: curr, type: "directory", unpacked });
      }
    }
  };
  const addFile = (relPath, content, { unpacked = false } = {}) => {
    ensureDir(relPath, unpacked);
    const buf = Buffer.isBuffer(content) ? content : Buffer.from(content, "utf8");
    streams.push({
      path: relPath,
      type: "file",
      unpacked,
      stat: { mode: 0o100644, size: buf.length },
      streamGenerator: () => Readable.from([buf]),
    });
  };

  addFile("package.json", JSON.stringify(packageJson, null, 2) + "\n");
  for (const [name, content] of Object.entries(serverFiles)) {
    addFile(`apps/server/dist/${name}`, content);
  }
  if (extraServerUnpacked) {
    for (const [name, content] of Object.entries(extraServerUnpacked)) {
      addFile(`apps/server/dist/${name}`, content, { unpacked: true });
    }
  }
  for (const [name, content] of Object.entries(clientFiles)) {
    addFile(`apps/server/dist/client/${name}`, content);
  }
  if (desktopMain !== null) {
    addFile("apps/desktop/dist-electron/main.cjs", desktopMain);
  }
  if (desktopPreload !== null) {
    addFile("apps/desktop/dist-electron/preload.cjs", desktopPreload);
  }
  for (const [relPath, content] of Object.entries(extraFiles)) {
    addFile(relPath, content);
  }
  for (const [relPath, content] of Object.entries(unpackedFiles)) {
    addFile(relPath, content, { unpacked: true });
  }
  for (const sym of symlinks) {
    ensureDir(sym.path, Boolean(sym.unpacked));
    streams.push({
      path: sym.path,
      type: "link",
      symlink: sym.target,
      unpacked: Boolean(sym.unpacked),
      stat: { mode: 0o120777, size: 0 },
      streamGenerator: () => Readable.from([]),
    });
  }

  await asar.createPackageFromStreams(asarPath, streams);
}

describe("extract-build-config.mjs — synthetic chunk layouts", () => {
  it("extracts pre-109b4f4f single-chunk layout (backticks/quotes)", () => {
    const chunks = [
      FAKE_SERVER_REDACT_CHUNK,
      {
        relPath: "apps/server/dist/relayTracing-OLD12345.mjs",
        text: `
          function readBuildTimeValue(e){return e===void 0?"":e.trim()}
          const a=normalizeSecureRelayUrl('${FAKE_RELAY_URL}')??"";
          const b=readBuildTimeValue("${FAKE_CLERK_KEY}");
          const c=readBuildTimeValue(\`${FAKE_CLERK_CLIENT_ID}\`);
          const go={tracesUrl:readBuildTimeValue('${FAKE_OTLP_URL}'),tracesDataset:readBuildTimeValue("${FAKE_OTLP_DATASET}"),tracesToken:readBuildTimeValue(\`${FAKE_OTLP_TOKEN}\`)};
          function resolveRelayClientTracingConfig(e=process.env,t=go){let n=e.T3CODE_RELAY_CLIENT_OTLP_TRACES_URL||t.tracesUrl;return n?t:null}
          function makeRelayUrlConfig(e=a){return e}
          function makeCloudCliOAuthConfig({clerkPublishableKeyFallback:e=b,clerkCliOAuthClientIdFallback:t=c}={}){return[e,t]}
          function resolveLoopbackAuthorizationStage(){return"nightly"}
        `,
      },
      {
        relPath: "apps/server/dist/config-OLD12345.mjs",
        text: `const releaseResourceAttributes=(e)=>({"t3code.release.channel":e}),Z="nightly";const r={...releaseResourceAttributes(Z,x)};`,
      },
    ];

    const cfg = extractBuildConfigFromServerChunks(chunks, {
      desktopMainTxt: FAKE_DESKTOP_MAIN,
      desktopPreloadTxt: FAKE_DESKTOP_PRELOAD,
      packageJson: { buildVersion: "0.1.17-nightly.20261216.6316", t3codeCommitHash: "d0f809d4fd89" },
    });

    assert.equal(cfg.relayUrl, FAKE_RELAY_URL);
    assert.equal(cfg.clerkPublishableKey, FAKE_CLERK_KEY);
    assert.equal(cfg.clerkCliOAuthClientId, FAKE_CLERK_CLIENT_ID);
    assert.equal(cfg.clerkJwtTemplate, FAKE_CLERK_JWT_TEMPLATE);
    assert.equal(cfg.otlpTracesUrl, FAKE_OTLP_URL);
    assert.equal(cfg.otlpTracesDataset, FAKE_OTLP_DATASET);
    assert.equal(cfg.otlpTracesToken, FAKE_OTLP_TOKEN);
    assert.equal(cfg.telemetryChannel, "nightly");
    assert.equal(cfg.buildChannel, "nightly");
  });

  it("extracts post-109b4f4f split chunks with minified alias Er(...) for OTLP", () => {
    const chunks = [
      FAKE_SERVER_REDACT_CHUNK,
      {
        relPath: "apps/server/dist/hasCloudPublicConfig-Be6ZCwIJ.mjs",
        text: `function readBuildTimeValue(e){return e===void 0?\`\`:e.trim()}const e=normalizeSecureRelayUrl(\`${FAKE_RELAY_URL}\`)??\`\`,t=readBuildTimeValue(\`${FAKE_CLERK_KEY}\`),n=readBuildTimeValue(\`${FAKE_CLERK_CLIENT_ID}\`),r=!!((normalizeSecureRelayUrl(process.env.T3CODE_RELAY_URL??\`\`)??e)&&(process.env.T3CODE_CLERK_PUBLISHABLE_KEY?.trim()||t)&&(process.env.T3CODE_CLERK_CLI_OAUTH_CLIENT_ID?.trim()||n));export{readBuildTimeValue as a,r as i,t as n,e as r,n as t};`,
      },
      {
        relPath: "apps/server/dist/relayTracing-B0aTsPfb.mjs",
        text: `import{a as Er,n as Dr,r as Or,t as Ar}from"./hasCloudPublicConfig-Be6ZCwIJ.mjs";const go={tracesUrl:Er(\`${FAKE_OTLP_URL}\`),tracesDataset:Er(\`${FAKE_OTLP_DATASET}\`),tracesToken:Er(\`${FAKE_OTLP_TOKEN}\`)};function resolveRelayClientTracingConfig(e=process.env,t=go){let n=e.T3CODE_RELAY_CLIENT_OTLP_TRACES_URL?.trim()||t.tracesUrl;return n?t:null}function makeRelayUrlConfig(e=Or){return e}function makeCloudCliOAuthConfig({clerkPublishableKeyFallback:e=Dr,clerkCliOAuthClientIdFallback:t=Ar}={}){return[e,t]}function resolveLoopbackAuthorizationStage(){return\`nightly\`}`,
      },
    ];

    const cfg = extractBuildConfigFromServerChunks(chunks, {
      desktopMainTxt: FAKE_DESKTOP_MAIN,
      desktopPreloadTxt: FAKE_DESKTOP_PRELOAD,
      packageJson: { buildVersion: "0.1.17-nightly.20261217.6347", t3codeCommitHash: "24076bc88d63" },
    });

    assert.equal(cfg.relayUrl, FAKE_RELAY_URL);
    assert.equal(cfg.clerkPublishableKey, FAKE_CLERK_KEY);
    assert.equal(cfg.clerkCliOAuthClientId, FAKE_CLERK_CLIENT_ID);
    assert.equal(cfg.otlpTracesUrl, FAKE_OTLP_URL);
    assert.equal(cfg.otlpTracesDataset, FAKE_OTLP_DATASET);
    assert.equal(cfg.otlpTracesToken, FAKE_OTLP_TOKEN);
    assert.equal(cfg.provenance.relayUrl.strategy, "tier1a-env-binding");
    assert.equal(cfg.provenance.otlpTraces.strategy, "otlp-resolveRelayClientTracingConfig-fallback");
  });

  it("extracts fully-inlined, reordered declarations and reordered OTLP property keys", () => {
    const chunks = [
      {
        relPath: "apps/server/dist/cloud-INLINED1.mjs",
        text: `
          const clientId = "${FAKE_CLERK_CLIENT_ID}";
          const relay = "${FAKE_RELAY_URL}";
          const pk = "${FAKE_CLERK_KEY}";
          const has = Boolean((normalizeSecureRelayUrl(process.env.T3CODE_RELAY_URL ?? "") ?? relay) && (process.env.T3CODE_CLERK_CLI_OAUTH_CLIENT_ID?.trim() || clientId) && (process.env.T3CODE_CLERK_PUBLISHABLE_KEY?.trim() || pk));
        `,
      },
      {
        relPath: "apps/server/dist/tracing-INLINED2.mjs",
        text: `
          const cfg = { tracesToken: "${FAKE_OTLP_TOKEN}", tracesDataset: "${FAKE_OTLP_DATASET}", tracesUrl: "${FAKE_OTLP_URL}" };
          const check = (env) => env.T3CODE_RELAY_CLIENT_OTLP_TRACES_URL || cfg.tracesUrl;
        `,
      },
    ];

    const cfg = extractBuildConfigFromServerChunks(chunks);
    assert.equal(cfg.relayUrl, FAKE_RELAY_URL);
    assert.equal(cfg.clerkPublishableKey, FAKE_CLERK_KEY);
    assert.equal(cfg.clerkCliOAuthClientId, FAKE_CLERK_CLIENT_ID);
    assert.equal(cfg.otlpTracesUrl, FAKE_OTLP_URL);
    assert.equal(cfg.otlpTracesDataset, FAKE_OTLP_DATASET);
    assert.equal(cfg.otlpTracesToken, FAKE_OTLP_TOKEN);
  });

  it("resolves cross-chunk ESM imports via Tier 1B even without hasCloudPublicConfig env bindings", () => {
    const chunks = [
      {
        relPath: "apps/server/dist/constHolder-AAA11111.mjs",
        text: `const u=normalizeSecureRelayUrl("${FAKE_RELAY_URL}")??"",k=x("${FAKE_CLERK_KEY}"),c=x("${FAKE_CLERK_CLIENT_ID}");export{u as r,k as n,c as t};`,
      },
      {
        relPath: "apps/server/dist/publicCfg-BBB22222.mjs",
        text: `import{r as Or,n as Dr,t as Ar}from"./constHolder-AAA11111.mjs";function makeRelayUrlConfig(e=Or){return e}function makeCloudCliOAuthConfig({clerkPublishableKeyFallback:e=Dr,clerkCliOAuthClientIdFallback:t=Ar}={}){return[e,t]}`,
      },
    ];

    const cfg = extractBuildConfigFromServerChunks(chunks);
    assert.equal(cfg.relayUrl, FAKE_RELAY_URL);
    assert.equal(cfg.clerkPublishableKey, FAKE_CLERK_KEY);
    assert.equal(cfg.clerkCliOAuthClientId, FAKE_CLERK_CLIENT_ID);
    assert.equal(cfg.provenance.relayUrl.strategy, "tier1b-makeRelayUrlConfig-esm");
    assert.equal(cfg.provenance.clerkPublishableKey.strategy, "tier1b-makeCloudCliOAuthConfig-esm");
  });

  it("allows official builds compiled with empty OTLP tracing values", () => {
    const chunks = [
      {
        relPath: "apps/server/dist/hasCloudPublicConfig-NOOTLP01.mjs",
        text: `const e=normalizeSecureRelayUrl("${FAKE_RELAY_URL}")??"",t=f("${FAKE_CLERK_KEY}"),n=f("${FAKE_CLERK_CLIENT_ID}"),r=!!((normalizeSecureRelayUrl(process.env.T3CODE_RELAY_URL??"")??e)&&(process.env.T3CODE_CLERK_PUBLISHABLE_KEY?.trim()||t)&&(process.env.T3CODE_CLERK_CLI_OAUTH_CLIENT_ID?.trim()||n));`,
      },
      {
        relPath: "apps/server/dist/relayTracing-NOOTLP02.mjs",
        text: `const go={tracesUrl:Er(""),tracesDataset:Er(""),tracesToken:Er("")};function resolveRelayClientTracingConfig(e=process.env,t=go){return e.T3CODE_RELAY_CLIENT_OTLP_TRACES_URL||t.tracesUrl}`,
      },
    ];

    const cfg = extractBuildConfigFromServerChunks(chunks);
    assert.equal(cfg.otlpTracesUrl, "");
    assert.equal(cfg.otlpTracesDataset, "");
    assert.equal(cfg.otlpTracesToken, "");
    assert.equal(cfg.provenance.otlpTraces.presentInBundle, true);
    assert.equal(cfg.provenance.otlpTraces.configured, false);
  });

  it("fails closed when T3CODE_RELAY_CLIENT_OTLP_TRACES_URL is referenced but tracing object cannot be extracted", () => {
    const chunks = [
      {
        relPath: "apps/server/dist/hasCloudPublicConfig-FAIL0001.mjs",
        text: `const e=normalizeSecureRelayUrl("${FAKE_RELAY_URL}")??"",t=f("${FAKE_CLERK_KEY}"),n=f("${FAKE_CLERK_CLIENT_ID}"),r=!!((normalizeSecureRelayUrl(process.env.T3CODE_RELAY_URL??"")??e)&&(process.env.T3CODE_CLERK_PUBLISHABLE_KEY?.trim()||t)&&(process.env.T3CODE_CLERK_CLI_OAUTH_CLIENT_ID?.trim()||n));`,
      },
      {
        relPath: "apps/server/dist/relayTracing-FAIL0002.mjs",
        text: `function resolveRelayClientTracingConfig(e=process.env){return e.T3CODE_RELAY_CLIENT_OTLP_TRACES_URL}`,
      },
    ];

    assert.throws(
      () => extractBuildConfigFromServerChunks(chunks),
      /T3CODE_RELAY_CLIENT_OTLP_TRACES_URL/,
    );
  });

  it("fails closed on partial OTLP tracing values", () => {
    const chunks = [
      {
        relPath: "apps/server/dist/hasCloudPublicConfig-PARTIAL1.mjs",
        text: `const e=normalizeSecureRelayUrl("${FAKE_RELAY_URL}")??"",t=f("${FAKE_CLERK_KEY}"),n=f("${FAKE_CLERK_CLIENT_ID}"),r=!!((normalizeSecureRelayUrl(process.env.T3CODE_RELAY_URL??"")??e)&&(process.env.T3CODE_CLERK_PUBLISHABLE_KEY?.trim()||t)&&(process.env.T3CODE_CLERK_CLI_OAUTH_CLIENT_ID?.trim()||n));`,
      },
      {
        relPath: "apps/server/dist/relayTracing-PARTIAL2.mjs",
        text: `const go={tracesUrl:Er("${FAKE_OTLP_URL}"),tracesDataset:Er(""),tracesToken:Er("")};function resolveRelayClientTracingConfig(e=process.env,t=go){return e.T3CODE_RELAY_CLIENT_OTLP_TRACES_URL||t.tracesUrl}`,
      },
    ];

    assert.throws(() => extractBuildConfigFromServerChunks(chunks), /partial OTLP/i);
  });

  it("fails closed when desktop preload connectConfig or main.cjs disagrees with server config", () => {
    const chunks = [
      {
        relPath: "apps/server/dist/hasCloudPublicConfig-DESK0001.mjs",
        text: `const e=normalizeSecureRelayUrl("${FAKE_RELAY_URL}")??"",t=f("${FAKE_CLERK_KEY}"),n=f("${FAKE_CLERK_CLIENT_ID}"),r=!!((normalizeSecureRelayUrl(process.env.T3CODE_RELAY_URL??"")??e)&&(process.env.T3CODE_CLERK_PUBLISHABLE_KEY?.trim()||t)&&(process.env.T3CODE_CLERK_CLI_OAUTH_CLIENT_ID?.trim()||n));`,
      },
    ];

    assert.throws(
      () =>
        extractBuildConfigFromServerChunks(chunks, {
          desktopPreloadTxt: `connectConfig: { "clerkPublishableKey": "${FAKE_CLERK_KEY}", "clerkJwtTemplate": "t3-relay", "relayUrl": "https://wrong.example.test" }`,
        }),
      /relayUrl/,
    );

    assert.throws(
      () =>
        extractBuildConfigFromServerChunks(chunks, {
          desktopMainTxt: `resolveDesktopClerkFrontendApiHostname("pk_live_Y2xlcmsud3JvbmcudGVzdCQ=")`,
        }),
      /Desktop main\.cjs Clerk publishable key/,
    );
  });

  it("redacts otlpTracesToken completely in redactBuildConfig and scrubPublicConfigEnv strips aliases", () => {
    const redacted = redactBuildConfig({
      relayUrl: FAKE_RELAY_URL,
      otlpTracesToken: FAKE_OTLP_TOKEN,
    });
    const serialized = JSON.stringify(redacted);
    assert.ok(!serialized.includes(FAKE_OTLP_TOKEN));
    assert.equal(redacted.otlpTracesTokenPresent, true);
    assert.equal(redacted.otlpTracesTokenLength, FAKE_OTLP_TOKEN.length);
    assert.equal(redacted.otlpTracesTokenSha256Prefix.length, 12);

    const scrubbed = scrubPublicConfigEnv({
      PATH: "/usr/bin",
      T3CODE_PACK_EXE: "1",
      VITE_CLERK_PUBLISHABLE_KEY: "stale",
      VITE_RELAY_OTLP_TRACES_TOKEN: "stale",
      EXPO_PUBLIC_CLERK_JWT_TEMPLATE: "stale",
      T3CODE_RELAY_URL: "stale",
    });
    assert.equal(scrubbed.PATH, "/usr/bin");
    assert.equal(scrubbed.T3CODE_PACK_EXE, undefined);
    assert.equal(scrubbed.VITE_CLERK_PUBLISHABLE_KEY, undefined);
    assert.equal(scrubbed.VITE_RELAY_OTLP_TRACES_TOKEN, undefined);
    assert.equal(scrubbed.EXPO_PUBLIC_CLERK_JWT_TEMPLATE, undefined);
    assert.equal(scrubbed.T3CODE_RELAY_URL, undefined);
  });

  it("extracts standalone Tier 1C paired calls, rejects ambiguous Tier 1C, and never runs cross-chunk [0,499] OAuth fallback", () => {
    // 1. Standalone Tier 1C (no Tier 1A env bindings, no Tier 1B make* helpers),
    //    even when OTLP object properties precede the paired readBuildTimeValue calls.
    const tier1cChunks = [
      {
        relPath: "apps/server/dist/legacySingle-AAA11111.mjs",
        text: `
          function readBuildTimeValue(e){return e===void 0?"":e.trim()}
          const go={tracesUrl:readBuildTimeValue("${FAKE_OTLP_URL}"),tracesDataset:readBuildTimeValue("${FAKE_OTLP_DATASET}"),tracesToken:readBuildTimeValue("${FAKE_OTLP_TOKEN}")};
          const a=normalizeSecureRelayUrl("${FAKE_RELAY_URL}")??"";
          const b=readBuildTimeValue("${FAKE_CLERK_KEY}");
          const c=readBuildTimeValue("${FAKE_CLERK_CLIENT_ID}");
        `,
      },
    ];
    const cfg = extractBuildConfigFromServerChunks(tier1cChunks);
    assert.equal(cfg.relayUrl, FAKE_RELAY_URL);
    assert.equal(cfg.clerkPublishableKey, FAKE_CLERK_KEY);
    assert.equal(cfg.clerkCliOAuthClientId, FAKE_CLERK_CLIENT_ID);
    assert.equal(cfg.provenance.relayUrl.strategy, "tier1c-normalizeSecureRelayUrl");
    assert.equal(cfg.provenance.clerkPublishableKey.strategy, "tier1c-readBuildTimeValue");
    assert.equal(cfg.provenance.clerkCliOAuthClientId.strategy, "tier1c-readBuildTimeValue");

    // 2. Split-chunk ordering: chunk 0 has pk ONLY, chunk 1 has OTLP/unrelated readBuildTimeValue
    //    (old code had pkIdx===-1 -> slice(0,499) grabbing "t3-relay-traces-test" across chunks!).
    const splitBadOrder = [
      {
        relPath: "apps/server/dist/cloudA-AAA11111.mjs",
        text: `const a=normalizeSecureRelayUrl("${FAKE_RELAY_URL}"),b=readBuildTimeValue("${FAKE_CLERK_KEY}");`,
      },
      {
        relPath: "apps/server/dist/relayTracing-BBB22222.mjs",
        text: `const d=readBuildTimeValue("${FAKE_OTLP_DATASET}");const go={tracesUrl:readBuildTimeValue("${FAKE_OTLP_URL}"),tracesDataset:d,tracesToken:readBuildTimeValue("${FAKE_OTLP_TOKEN}")};`,
      },
    ];
    assert.throws(
      () => extractBuildConfigFromServerChunks(splitBadOrder),
      /Failed to extract valid T3CODE_CLERK_CLI_OAUTH_CLIENT_ID/,
    );

    // 3. Ambiguous Tier 1C: two valid paired readBuildTimeValue candidates in the same chunk -> rejected!
    const ambiguousTier1c = [
      {
        relPath: "apps/server/dist/ambig-CCC33333.mjs",
        text: `
          const a=normalizeSecureRelayUrl("${FAKE_RELAY_URL}");
          const x=readBuildTimeValue("candidateOne1111"),b=readBuildTimeValue("${FAKE_CLERK_KEY}"),c=readBuildTimeValue("candidateTwo2222");
        `,
      },
    ];
    assert.throws(
      () => extractBuildConfigFromServerChunks(ambiguousTier1c),
      /ambiguous|Failed to extract valid T3CODE_CLERK_CLI_OAUTH_CLIENT_ID/i,
    );
  });

  it("scopes variable-binding lookup strictly so reused minified identifiers in closed/outer scopes cannot leak", () => {
    // 1. Closed earlier function binds `n` to an unrelated 8-128 char token while module scope binds `n` dynamically.
    const leakedFromClosedFn = [
      {
        relPath: "apps/server/dist/scoped-AAA11111.mjs",
        text: `
          function unrelatedHelper() { const n = "unrelatedToken999"; return n; }
          const e = normalizeSecureRelayUrl("${FAKE_RELAY_URL}") ?? "";
          const t = readBuildTimeValue("${FAKE_CLERK_KEY}");
          const n = computeRuntimeClientId();
          const r = Boolean((normalizeSecureRelayUrl(process.env.T3CODE_RELAY_URL ?? "") ?? e) && (process.env.T3CODE_CLERK_PUBLISHABLE_KEY?.trim() || t) && (process.env.T3CODE_CLERK_CLI_OAUTH_CLIENT_ID?.trim() || n));
        `,
      },
    ];
    assert.throws(
      () => extractBuildConfigFromServerChunks(leakedFromClosedFn),
      /Failed to extract valid T3CODE_CLERK_CLI_OAUTH_CLIENT_ID/,
    );

    // 2. Inner scope shadows outer `n` with empty string -> must NOT walk past shadowing `n = ""`!
    const shadowedByEmpty = [
      {
        relPath: "apps/server/dist/shadow-BBB22222.mjs",
        text: `
          const n = "outerWrongToken999";
          function checkCloud() {
            const e = "${FAKE_RELAY_URL}";
            const t = "${FAKE_CLERK_KEY}";
            const n = "";
            return (normalizeSecureRelayUrl(process.env.T3CODE_RELAY_URL ?? "") ?? e) && (process.env.T3CODE_CLERK_PUBLISHABLE_KEY?.trim() || t) && (process.env.T3CODE_CLERK_CLI_OAUTH_CLIENT_ID?.trim() || n);
          }
        `,
      },
    ];
    assert.throws(
      () => extractBuildConfigFromServerChunks(shadowedByEmpty),
      /Failed to extract valid T3CODE_CLERK_CLI_OAUTH_CLIENT_ID/,
    );
  });

  it("fails closed on extraction tier conflicts and channel mismatches vs packageJson", () => {
    // Tier 1A vs Tier 1B conflict on relayUrl
    const conflictingTiers = [
      {
        relPath: "apps/server/dist/conflict-AAA11111.mjs",
        text: `
          const e = "${FAKE_RELAY_URL}";
          const t = "${FAKE_CLERK_KEY}";
          const n = "${FAKE_CLERK_CLIENT_ID}";
          const r = (normalizeSecureRelayUrl(process.env.T3CODE_RELAY_URL ?? "") ?? e) && (process.env.T3CODE_CLERK_PUBLISHABLE_KEY?.trim() || t) && (process.env.T3CODE_CLERK_CLI_OAUTH_CLIENT_ID?.trim() || n);
          function makeRelayUrlConfig(x = "https://other-relay.example.test") { return x; }
        `,
      },
    ];
    assert.throws(
      () => extractBuildConfigFromServerChunks(conflictingTiers),
      /Conflicting relayUrl values extracted across strategies/,
    );

    // Compiled telemetryChannel / buildChannel disagreeing with packageJson.buildVersion
    const wrongChannelChunks = [
      {
        relPath: "apps/server/dist/hasCloudPublicConfig-AAA11111.mjs",
        text: `const e="${FAKE_RELAY_URL}",t="${FAKE_CLERK_KEY}",n="${FAKE_CLERK_CLIENT_ID}",r=(normalizeSecureRelayUrl(process.env.T3CODE_RELAY_URL??"")??e)&&(process.env.T3CODE_CLERK_PUBLISHABLE_KEY?.trim()||t)&&(process.env.T3CODE_CLERK_CLI_OAUTH_CLIENT_ID?.trim()||n);function resolveLoopbackAuthorizationStage(){return"latest"}`,
      },
    ];
    assert.throws(
      () =>
        extractBuildConfigFromServerChunks(wrongChannelChunks, {
          packageJson: { buildVersion: "0.1.17-nightly.20261217.6347" },
        }),
      /Compiled buildChannel \(latest\) disagrees/,
    );
  });

  it("resolves recursive export * chains with cycle guard, emits OTLP-absent warning, and resolves identifier-bound connectConfig", () => {
    // Multi-hop `export * from` plus cycle (`cycleA <-> cycleB`) + missing OTLP warning
    const starChunks = [
      {
        relPath: "apps/server/dist/leaf-AAA11111.mjs",
        text: `const u=normalizeSecureRelayUrl("${FAKE_RELAY_URL}")??"",k=f("${FAKE_CLERK_KEY}"),c=f("${FAKE_CLERK_CLIENT_ID}");export{u as r,k as n,c as t};`,
      },
      {
        relPath: "apps/server/dist/cycleA-BBB22222.mjs",
        text: `export * from "./cycleB-CCC33333.mjs";`,
      },
      {
        relPath: "apps/server/dist/cycleB-CCC33333.mjs",
        text: `export * from "./cycleA-BBB22222.mjs"; export * from "./leaf-AAA11111.mjs";`,
      },
      {
        relPath: "apps/server/dist/barrel-DDD44444.mjs",
        text: `export * from "./cycleA-BBB22222.mjs";`,
      },
      {
        relPath: "apps/server/dist/consumer-EEE55555.mjs",
        text: `import{r as Or,n as Dr,t as Ar}from"./barrel-DDD44444.mjs";function makeRelayUrlConfig(e=Or){return e}function makeCloudCliOAuthConfig({clerkPublishableKeyFallback:e=Dr,clerkCliOAuthClientIdFallback:t=Ar}={}){return[e,t]}`,
      },
    ];

    // Identifier-bound connectConfig (with nested identifier fields)
    const identBoundPreload = `
      const pk = "${FAKE_CLERK_KEY}";
      const tmpl = "${FAKE_CLERK_JWT_TEMPLATE}";
      const url = "${FAKE_RELAY_URL}";
      const bridgeConnect = { clerkPublishableKey: pk, clerkJwtTemplate: tmpl, relayUrl: url };
      const aliasConnect = bridgeConnect;
      electron.contextBridge.exposeInMainWorld("desktopBridge", { connectConfig: aliasConnect });
    `;
    const cfg = extractBuildConfigFromServerChunks(starChunks, {
      desktopPreloadTxt: identBoundPreload,
    });
    assert.equal(cfg.relayUrl, FAKE_RELAY_URL);
    assert.equal(cfg.clerkPublishableKey, FAKE_CLERK_KEY);
    assert.equal(cfg.clerkCliOAuthClientId, FAKE_CLERK_CLIENT_ID);
    assert.equal(cfg.clerkJwtTemplate, FAKE_CLERK_JWT_TEMPLATE);
    assert.equal(cfg.provenance.clerkJwtTemplate.status, "extracted");
    assert.ok(
      cfg.warnings.some((w) => w.includes("T3CODE_RELAY_CLIENT_OTLP_TRACES_URL")),
      `Expected explicit OTLP missing warning, got: ${JSON.stringify(cfg.warnings)}`,
    );

    // Shorthand `{ connectConfig }` in preload
    const shorthandPreload = `
      const connectConfig = { clerkPublishableKey: "${FAKE_CLERK_KEY}", clerkJwtTemplate: "${FAKE_CLERK_JWT_TEMPLATE}", relayUrl: "${FAKE_RELAY_URL}" };
      electron.contextBridge.exposeInMainWorld("desktopBridge", { connectConfig });
    `;
    const shorthandCfg = extractBuildConfigFromServerChunks(starChunks, {
      desktopPreloadTxt: shorthandPreload,
    });
    assert.equal(shorthandCfg.clerkJwtTemplate, FAKE_CLERK_JWT_TEMPLATE);
    assert.equal(shorthandCfg.provenance.clerkJwtTemplate.status, "extracted");

    // Non-null unextractable connectConfig MUST emit explicit warning (never silently swallow null)
    const unextractablePreload = `
      const dynCfg = computeConnectConfig();
      electron.contextBridge.exposeInMainWorld("desktopBridge", { connectConfig: dynCfg });
    `;
    const unextCfg = extractBuildConfigFromServerChunks(starChunks, {
      desktopPreloadTxt: unextractablePreload,
    });
    assert.equal(unextCfg.clerkJwtTemplate, "");
    assert.equal(unextCfg.provenance.clerkJwtTemplate.status, "unextractable");
    assert.ok(
      unextCfg.warnings.some((w) => w.includes("non-null connectConfig that could not be extracted")),
      `Expected unextractable connectConfig warning, got: ${JSON.stringify(unextCfg.warnings)}`,
    );

    // Explicit `connectConfig: null` emits NO connectConfig warning
    const nullPreload = `electron.contextBridge.exposeInMainWorld("desktopBridge", { connectConfig: null });`;
    const nullCfg = extractBuildConfigFromServerChunks(starChunks, {
      desktopPreloadTxt: nullPreload,
    });
    assert.equal(nullCfg.provenance.clerkJwtTemplate.status, "explicit-null");
    assert.ok(!nullCfg.warnings.some((w) => w.includes("connectConfig")));
  });

  it("classifies 8-letter entrypoint words like codex-launcher.mjs as entrypoints and hashed chunks accurately", () => {
    assert.equal(isHashedChunkFilename("bin.mjs"), false);
    assert.equal(isHashedChunkFilename("claude-history-worker.mjs"), false);
    assert.equal(isHashedChunkFilename("codex-launcher.mjs"), false);
    assert.equal(isHashedChunkFilename("my-a-worker.mjs"), false);
    assert.equal(isHashedChunkFilename("hasCloudPublicConfig-Be6ZCwIJ.mjs"), true);
    assert.equal(isHashedChunkFilename("server-D-URXPfl.mjs"), true);
    assert.equal(isHashedChunkFilename("ProjectionMaintenance-r2c0cihu.mjs"), true);
    assert.equal(isHashedChunkFilename("Errors-DLMWLZNR.mjs"), true);

    const syntheticHeader = {
      files: {
        apps: {
          files: {
            server: {
              files: {
                dist: {
                  files: {
                    "bin.mjs": { size: 10 },
                    "claude-history-worker.mjs": { size: 10 },
                    "codex-launcher.mjs": { size: 10 },
                    "hasCloudPublicConfig-Be6ZCwIJ.mjs": { size: 10 },
                    "ProjectionMaintenance-r2c0cihu.mjs": { size: 10 },
                    client: { files: { "index.html": { size: 10 } } },
                  },
                },
              },
            },
          },
        },
      },
    };
    assert.deepEqual(getServerEntrypointsFromHeader(syntheticHeader), [
      "bin.mjs",
      "claude-history-worker.mjs",
      "codex-launcher.mjs",
    ]);
  });

  it("Tier 1C ignores comment-only semantic anchors and isolates sibling scopes at equal brace depth (#4)", () => {
    // 1. Comment-only anchor (`// T3CODE_CLERK_CLI_OAUTH_CLIENT_ID makeCloudCliOAuthConfig`) must NOT
    //    allow non-paired `readBuildTimeValue` extraction in the same chunk.
    const commentOnlyAnchor = [
      {
        relPath: "apps/server/dist/misc-AAA11111.mjs",
        text: `
          // T3CODE_CLERK_CLI_OAUTH_CLIENT_ID makeCloudCliOAuthConfig hasCloudPublicConfig
          /* clerkCliOAuthClientIdFallback */
          const a = normalizeSecureRelayUrl("${FAKE_RELAY_URL}");
          const b = readBuildTimeValue("${FAKE_CLERK_KEY}");
          doUnrelatedWork();
          const unrelated = readBuildTimeValue("unrelatedToken999");
        `,
      },
    ];
    assert.throws(
      () => extractBuildConfigFromServerChunks(commentOnlyAnchor),
      /Failed to extract valid T3CODE_CLERK_CLI_OAUTH_CLIENT_ID/,
    );

    // 2. Sibling functions at equal braceDepth=1 must NEVER cross-contaminate even when a real
    //    semantic anchor token (`hasCloudPublicConfig`) exists in the chunk.
    const siblingFns = [
      {
        relPath: "apps/server/dist/hasCloudPublicConfig-SIB00001.mjs",
        text: `
          const marker = hasCloudPublicConfig;
          const a = normalizeSecureRelayUrl("${FAKE_RELAY_URL}");
          function initPk() {
            const b = readBuildTimeValue("${FAKE_CLERK_KEY}");
            return b;
          }
          function initOther() {
            const c = readBuildTimeValue("unrelatedToken999");
            return c;
          }
        `,
      },
    ];
    assert.throws(
      () => extractBuildConfigFromServerChunks(siblingFns),
      /Failed to extract valid T3CODE_CLERK_CLI_OAUTH_CLIENT_ID/,
    );

    // 3. Sibling arrow functions (block body and concise expression body) & sibling parameter scopes
    const siblingArrows = [
      {
        relPath: "apps/server/dist/hasCloudPublicConfig-SIB00002.mjs",
        text: `
          const a = normalizeSecureRelayUrl("${FAKE_RELAY_URL}");
          const f1 = () => { const b = readBuildTimeValue("${FAKE_CLERK_KEY}"); return b; };
          const f2 = () => { const c = readBuildTimeValue("unrelatedToken999"); return c; };
        `,
      },
    ];
    assert.throws(
      () => extractBuildConfigFromServerChunks(siblingArrows),
      /Failed to extract valid T3CODE_CLERK_CLI_OAUTH_CLIENT_ID/,
    );

    const siblingConciseArrows = [
      {
        relPath: "apps/server/dist/hasCloudPublicConfig-SIB00003.mjs",
        text: `
          const a = normalizeSecureRelayUrl("${FAKE_RELAY_URL}");
          const f1 = () => (b = readBuildTimeValue("${FAKE_CLERK_KEY}"));
          const f2 = () => (c = readBuildTimeValue("unrelatedToken999"));
        `,
      },
    ];
    assert.throws(
      () => extractBuildConfigFromServerChunks(siblingConciseArrows),
      /Failed to extract valid T3CODE_CLERK_CLI_OAUTH_CLIENT_ID/,
    );

    const siblingFnParams = [
      {
        relPath: "apps/server/dist/hasCloudPublicConfig-SIB00004.mjs",
        text: `
          const a = normalizeSecureRelayUrl("${FAKE_RELAY_URL}");
          function f1(b = readBuildTimeValue("${FAKE_CLERK_KEY}")) { return b; }
          function f2(c = readBuildTimeValue("unrelatedToken999")) { return c; }
        `,
      },
    ];
    assert.throws(
      () => extractBuildConfigFromServerChunks(siblingFnParams),
      /Failed to extract valid T3CODE_CLERK_CLI_OAUTH_CLIENT_ID/,
    );

    // 4. Same lexical function scope WITH a real semantic anchor still extracts cleanly.
    const sameFnScope = [
      {
        relPath: "apps/server/dist/cloud-SAME0001.mjs",
        text: `
          const anchor = hasCloudPublicConfig;
          const a = normalizeSecureRelayUrl("${FAKE_RELAY_URL}");
          function initCloud() {
            const b = readBuildTimeValue("${FAKE_CLERK_KEY}");
            setupStep();
            const c = readBuildTimeValue("${FAKE_CLERK_CLIENT_ID}");
            return [b, c];
          }
          function unrelatedSibling() {
            const d = readBuildTimeValue("unrelatedToken999");
            return d;
          }
        `,
      },
    ];
    const cfg = extractBuildConfigFromServerChunks(sameFnScope);
    assert.equal(cfg.clerkCliOAuthClientId, FAKE_CLERK_CLIENT_ID);
  });

  it("extractChannelsFromChunks ignores comment-only buildChannel and telemetryChannel spoofs (#12)", () => {
    const chunks = [
      {
        relPath: "apps/server/dist/hasCloudPublicConfig-CHN00001.mjs",
        text: `
          // function resolveLoopbackAuthorizationStage() { return "latest"; }
          /* const releaseResourceAttributes = (e) => ({ "t3code.release.channel": e });
             const r = { ...releaseResourceAttributes("dev", x) }; */
          const fakeBuildStr = 'function resolveLoopbackAuthorizationStage(){return"latest"}';
          const e = normalizeSecureRelayUrl("${FAKE_RELAY_URL}") ?? "";
          const t = readBuildTimeValue("${FAKE_CLERK_KEY}");
          const n = readBuildTimeValue("${FAKE_CLERK_CLIENT_ID}");
          const ok = !!((normalizeSecureRelayUrl(process.env.T3CODE_RELAY_URL ?? "") ?? e) && (process.env.T3CODE_CLERK_PUBLISHABLE_KEY?.trim() || t) && (process.env.T3CODE_CLERK_CLI_OAUTH_CLIENT_ID?.trim() || n));
        `,
      },
    ];
    // Must NOT throw channel mismatch against nightly packageJson, and provenance must stay version-derived.
    const cfg = extractBuildConfigFromServerChunks(chunks, {
      packageJson: { buildVersion: "0.1.17-nightly.20261217.6347", t3codeCommitHash: "24076bc88d63" },
    });
    assert.equal(cfg.buildChannel, "nightly");
    assert.equal(cfg.telemetryChannel, "nightly");
    assert.equal(cfg.provenance.buildChannel.strategy, "version-derived");
    assert.equal(cfg.provenance.telemetryChannel.strategy, "version-derived");
  });

  it("extractRelativeChunkImports parses real ESM .mjs/.js/.cjs imports with ?query/#hash stripped and ignores plain string literals (#12)", () => {
    const sample = `
      // import "./commented-out.mjs";
      /* export * from "./block-comment.js"; */
      const doc = 'import "./footer.js"; import "./fake-in-string.mjs"; export * from "./also-fake.cjs";';
      const tpl = \`import("./in-template.mjs")\`;
      const rx = /from "\\.\/in-regex\\.mjs"/;
      obj.import("./method-call.mjs");
      tag.from\`./tagged-template.js\`;
      import { a } from "./chunkA-AAA11111.mjs?v=1";
      import "./sideEffect-BBB22222.mjs#frag";
      export * from "./reexport-CCC33333.cjs?raw=1#top";
      export { b } from "../shared-DDD44444.js";
      const lazyMjs = () => import("./lazy-EEE55555.mjs?cache=bust");
      const lazyJs = () => import("./footer.js");
      const lazyCjs = () => import(\`./helper-FFF66666.cjs#section\`);
      const nonJsAsset = () => import("./data.json");
    `;
    assert.deepEqual(extractRelativeChunkImports(sample), [
      "../shared-DDD44444.js",
      "./chunkA-AAA11111.mjs",
      "./footer.js",
      "./helper-FFF66666.cjs",
      "./lazy-EEE55555.mjs",
      "./reexport-CCC33333.cjs",
      "./sideEffect-BBB22222.mjs",
    ]);

    // Shared verifyServerDistImportGraph validates .mjs/.js/.cjs and strips ?query/#hash
    const okChunks = [
      {
        relPath: "apps/server/dist/bin.mjs",
        text: `
          const literalOnly = 'import "./footer.js"; import("./nope.cjs");';
          import "./helper.js?v=1";
          export * from "./compat.cjs#hash";
          const load = () => import("./chunk-AAA11111.mjs?v=2#init");
        `,
      },
      { relPath: "apps/server/dist/helper.js", text: `export const h = 1;` },
      { relPath: "apps/server/dist/compat.cjs", text: `module.exports = {};` },
      { relPath: "apps/server/dist/chunk-AAA11111.mjs", text: `export const c = 2;` },
    ];
    assert.deepEqual(verifyServerDistImportGraph(okChunks), []);

    const badChunks = [
      {
        relPath: "apps/server/dist/bin.mjs",
        text: `
          const literalOnly = 'import "./footer.js";';
          import "./missing.js";
          export { x } from "./missing.cjs";
          const load = () => import("./missing-query.mjs?v=1");
        `,
      },
    ];
    assert.deepEqual(verifyServerDistImportGraph(badChunks), [
      "bin.mjs -> ./missing-query.mjs",
      "bin.mjs -> ./missing.cjs",
      "bin.mjs -> ./missing.js",
    ]);
  });

  it("extractRelativeChunkImports unwraps parenthesized static dynamic import(...) specifiers and rejects dynamic expressions/property calls (#16)", () => {
    const sample = `
      const a = () => import(("./missing.js"));
      const b = () => import((("./a.mjs")), { with: { type: "javascript" } });
      const c = () => import(((\`./tpl.cjs?v=1#frag\`)));
      const d = () => import( /* comment */ ( "./commented.mjs" ) , { with: {} } );
      // Reject dynamic concatenations, comma/member expressions, and property calls
      const bad1 = () => import("./" + x);
      const bad2 = () => import(("./" + x));
      const bad3 = () => import(("./concat-after.mjs") + x);
      const bad4 = () => import(("./comma-first.mjs", "./comma-second.mjs"));
      const bad5 = () => import(("./member-call.mjs").trim());
      const bad6 = () => import(((\`./\${x}.mjs\`)));
      obj.import(("./prop-call.js"));
      obj?.import((("./opt-prop-call.mjs")), { with: {} });
    `;
    assert.deepEqual(extractRelativeChunkImports(sample), [
      "./a.mjs",
      "./commented.mjs",
      "./missing.js",
      "./tpl.cjs",
    ]);

    const badChunks = [
      {
        relPath: "apps/server/dist/bin.mjs",
        text: `
          const f1 = () => import(("./missing.js"));
          const f2 = () => import((("./a.mjs")), { with: { type: "javascript" } });
          obj.import(("./ignored-prop.js"));
        `,
      },
    ];
    assert.deepEqual(verifyServerDistImportGraph(badChunks), [
      "bin.mjs -> ./a.mjs",
      "bin.mjs -> ./missing.js",
    ]);
  });
});

describe("checkViteConfigDefineDrift", () => {
  it("passes on known keys and ignores comments/strings/regexes", () => {
    withTempDir((dir) => {
      fs.mkdirSync(path.join(dir, "apps/server"), { recursive: true });
      fs.mkdirSync(path.join(dir, "apps/desktop"), { recursive: true });
      fs.writeFileSync(
        path.join(dir, "apps/server/vite.config.ts"),
        `
        // __T3CODE_BUILD_COMMENTED_OUT__: "ignored"
        /* __T3CODE_BUILD_BLOCK_COMMENT__: "ignored" */
        const ch = /^[^-+]+-(?:nightly|preview)\\./.test("1.0") ? "nightly" : "latest";
        const url = "https://example.test // not a comment";
        export default { pack: { define: {
          ${buildKnownServerDefineProps({ __T3CODE_BUILD_CHANNEL__: "JSON.stringify(ch)" })}
        } } };
        `,
      );
      fs.writeFileSync(
        path.join(dir, "apps/desktop/vite.config.ts"),
        `
        const rx = /[\\\\/]src[\\\\/]preview[\\\\/]PageWorld\\.ts$/;
        const publicConfigDefine = {
          __T3CODE_BUILD_CLERK_PUBLISHABLE_KEY__: JSON.stringify(""),
          __T3CODE_BUILD_CONNECT_CONFIG__: JSON.stringify(null),
        };
        `,
      );

      const report = checkViteConfigDefineDrift(dir);
      assert.equal(report.ok, true, report.errors.join("; "));
      assert.deepEqual(report.server.unknownKeys, []);
      assert.deepEqual(report.desktop.unknownKeys, []);
    });
  });

  it("fails closed when an unknown __T3CODE_*__ define key is added", () => {
    withTempDir((dir) => {
      fs.mkdirSync(path.join(dir, "apps/server"), { recursive: true });
      fs.writeFileSync(
        path.join(dir, "apps/server/vite.config.ts"),
        `export default { pack: { define: {
          __T3CODE_BUILD_CHANNEL__: "nightly",
          __T3CODE_BUILD_NEW_FUTURE_KEY__: "abc",
        } } };`,
      );
      const report = checkViteConfigDefineDrift(dir, { target: "server" });
      assert.equal(report.ok, false);
      assert.deepEqual(report.server.unknownKeys, ["__T3CODE_BUILD_NEW_FUTURE_KEY__"]);
      assert.ok(report.errors.some((e) => e.includes("__T3CODE_BUILD_NEW_FUTURE_KEY__")));
    });
  });

  it("catches quoted, computed, and spread define keys while ignoring string/template/regex/type false positives", () => {
    withTempDir((dir) => {
      fs.mkdirSync(path.join(dir, "apps/server"), { recursive: true });
      fs.mkdirSync(path.join(dir, "apps/desktop"), { recursive: true });

      // Quoted, computed, const-computed, and spread unknown keys in server vite.config.ts
      fs.writeFileSync(
        path.join(dir, "apps/server/vite.config.ts"),
        `
        type IgnoredType = { __T3CODE_BUILD_TYPE_IGNORED__: string };
        interface IgnoredIface { "__T3CODE_BUILD_IFACE_IGNORED__": string }
        const inStr = '"__T3CODE_BUILD_STRING_IGNORED__": "x"';
        const inTpl = \`__T3CODE_BUILD_TPL_IGNORED__: \${inStr}\`;
        const inRegex = /"__T3CODE_BUILD_REGEX_IGNORED__":/;
        const COMP_KEY = "__T3CODE_BUILD_CONST_COMPUTED__";
        const spreadObj = {
          ["__T3CODE_BUILD_SPREAD_COMPUTED__"]: JSON.stringify("1"),
        };
        export default {
          pack: {
            define: {
              ...spreadObj,
              ...(true ? { "__T3CODE_BUILD_COND_SPREAD__": "1" } : {}),
              __T3CODE_BUILD_CHANNEL__: '"__T3CODE_BUILD_VAL_IGNORED__": 1',
              "__T3CODE_BUILD_QUOTED_UNKNOWN__": JSON.stringify("x"),
              ["__T3CODE_BUILD_BRACKET_UNKNOWN__"]: JSON.stringify("y"),
              [COMP_KEY]: JSON.stringify("z"),
            },
          },
        };
        `,
      );

      // Unknown desktop define key
      fs.writeFileSync(
        path.join(dir, "apps/desktop/vite.config.ts"),
        `
        const publicConfigDefine = {
          __T3CODE_BUILD_CLERK_PUBLISHABLE_KEY__: JSON.stringify(""),
          __T3CODE_BUILD_CONNECT_CONFIG__: JSON.stringify(null),
          "__T3CODE_BUILD_UNKNOWN_DESKTOP__": JSON.stringify("oops"),
        };
        export default { pack: [{ define: publicConfigDefine }] };
        `,
      );

      const report = checkViteConfigDefineDrift(dir);
      assert.equal(report.ok, false);
      assert.deepEqual(report.server.unknownKeys, [
        "__T3CODE_BUILD_BRACKET_UNKNOWN__",
        "__T3CODE_BUILD_COND_SPREAD__",
        "__T3CODE_BUILD_CONST_COMPUTED__",
        "__T3CODE_BUILD_QUOTED_UNKNOWN__",
        "__T3CODE_BUILD_SPREAD_COMPUTED__",
      ]);
      assert.ok(!report.server.foundKeys.includes("__T3CODE_BUILD_STRING_IGNORED__"));
      assert.ok(!report.server.foundKeys.includes("__T3CODE_BUILD_TPL_IGNORED__"));
      assert.ok(!report.server.foundKeys.includes("__T3CODE_BUILD_REGEX_IGNORED__"));
      assert.ok(!report.server.foundKeys.includes("__T3CODE_BUILD_VAL_IGNORED__"));
      assert.ok(!report.server.foundKeys.includes("__T3CODE_BUILD_TYPE_IGNORED__"));
      assert.ok(!report.server.foundKeys.includes("__T3CODE_BUILD_IFACE_IGNORED__"));
      assert.deepEqual(report.desktop.unknownKeys, ["__T3CODE_BUILD_UNKNOWN_DESKTOP__"]);
    });
  });

  it("evaluates static string concatenation and fails closed on unresolved computed keys or spreads (#11)", () => {
    withTempDir((dir) => {
      fs.mkdirSync(path.join(dir, "apps/server"), { recursive: true });
      fs.mkdirSync(path.join(dir, "apps/desktop"), { recursive: true });

      // 1. Static string concat + const concat + template concat resolve and catch unknown keys
      fs.writeFileSync(
        path.join(dir, "apps/server/vite.config.ts"),
        `
        const PREFIX = "__T3CODE_";
        const SUFFIX = "TPL_NEW__";
        const COMBINED = PREFIX + "CONST_NEW__";
        const useExtra = true;
        export default {
          pack: {
            define: {
              ["__T3CODE_" + "BUILD_CHANNEL__"]: JSON.stringify("nightly"),
              ...(useExtra && { __T3CODE_TELEMETRY_CHANNEL__: JSON.stringify("nightly") }),
              ...(useExtra ? { __T3CODE_BUILD_RELAY_URL__: JSON.stringify("") } : undefined),
              ["__T3CODE_" + "NEW__"]: JSON.stringify("1"),
              [PREFIX + "PREFIX_NEW__"]: JSON.stringify("2"),
              [COMBINED]: JSON.stringify("3"),
              [\`__T3CODE_\${SUFFIX}\`]: JSON.stringify("4"),
            },
          },
        };
        `,
      );
      const concatReport = checkViteConfigDefineDrift(dir, { target: "server" });
      assert.equal(concatReport.ok, false);
      assert.deepEqual(concatReport.server.unresolved, []);
      assert.deepEqual(concatReport.server.unknownKeys, [
        "__T3CODE_CONST_NEW__",
        "__T3CODE_NEW__",
        "__T3CODE_PREFIX_NEW__",
        "__T3CODE_TPL_NEW__",
      ]);

      // 2. Unresolved computed define key fails closed even when known keys are present
      fs.writeFileSync(
        path.join(dir, "apps/server/vite.config.ts"),
        `
        export default {
          pack: {
            define: {
              __T3CODE_BUILD_CHANNEL__: JSON.stringify("nightly"),
              [dynamicKeyName]: JSON.stringify("oops"),
              ["__T3CODE_" + getDynamicSuffix()]: JSON.stringify("oops2"),
            },
          },
        };
        `,
      );
      const unresolvedKeyReport = checkViteConfigDefineDrift(dir, { target: "server" });
      assert.equal(unresolvedKeyReport.ok, false);
      assert.equal(unresolvedKeyReport.server.unresolved.length, 2);
      assert.ok(
        unresolvedKeyReport.errors.some((e) => e.includes("Unresolved dynamic/spread define expression")),
      );

      // 3. Unresolved spread identifier (`...importedDefines`) fails closed in server & desktop
      fs.writeFileSync(
        path.join(dir, "apps/server/vite.config.ts"),
        `
        import { importedDefines } from "./external-defines.ts";
        export default {
          pack: {
            define: {
              __T3CODE_BUILD_CHANNEL__: JSON.stringify("nightly"),
              ...importedDefines,
            },
          },
        };
        `,
      );
      fs.writeFileSync(
        path.join(dir, "apps/desktop/vite.config.ts"),
        `
        import { importedDesktopDefines } from "./external-defines.ts";
        const publicConfigDefine = {
          __T3CODE_BUILD_CLERK_PUBLISHABLE_KEY__: JSON.stringify(""),
          __T3CODE_BUILD_CONNECT_CONFIG__: JSON.stringify(null),
          ...importedDesktopDefines,
        };
        export default { pack: [{ define: publicConfigDefine }] };
        `,
      );
      const spreadReport = checkViteConfigDefineDrift(dir);
      assert.equal(spreadReport.ok, false);
      assert.ok(spreadReport.server.unresolved.some((u) => u.includes("importedDefines")));
      assert.ok(spreadReport.desktop.unresolved.some((u) => u.includes("importedDesktopDefines")));
      assert.ok(spreadReport.errors.some((e) => e.includes("apps/server/vite.config.ts")));
      assert.ok(spreadReport.errors.some((e) => e.includes("apps/desktop/vite.config.ts")));
    });
  });

  it("audits computed [\"define\"]: properties (string, template, concat, const) and ignores TS indexed/inline types (#16)", () => {
    withTempDir((dir) => {
      fs.mkdirSync(path.join(dir, "apps/server"), { recursive: true });
      fs.mkdirSync(path.join(dir, "apps/desktop"), { recursive: true });

      // 1. Valid keys under computed `["define"]:` & `["def" + "ine"]:` + TS indexed/inline type annotations pass cleanly
      fs.writeFileSync(
        path.join(dir, "apps/server/vite.config.ts"),
        `
        type ConfigShape = { ["define"]: Record<string, string> };
        type IndexedDef = ConfigShape["define"];
        interface IConfig { ["define"]: Record<string, string>; }
        const typedCfg: { ["define"]: Record<string, string> } = {
          ["def" + "ine"]: {
            ${buildKnownServerDefineProps()}
          },
        } satisfies { ["define"]: Record<string, string> };
        export default { pack: typedCfg };
        `,
      );
      fs.writeFileSync(
        path.join(dir, "apps/desktop/vite.config.ts"),
        `
        const DEF_KEY = "define";
        export default {
          pack: [{
            [DEF_KEY]: {
              __T3CODE_BUILD_CLERK_PUBLISHABLE_KEY__: JSON.stringify(""),
              __T3CODE_BUILD_CONNECT_CONFIG__: JSON.stringify(null),
            },
          }],
        };
        `,
      );
      const validReport = checkViteConfigDefineDrift(dir);
      assert.equal(validReport.ok, true, validReport.errors.join("; "));
      assert.deepEqual(validReport.server.unknownKeys, []);
      assert.deepEqual(validReport.server.missingKeys, []);
      assert.deepEqual(validReport.server.unresolved, []);
      assert.deepEqual(validReport.desktop.unknownKeys, []);
      assert.deepEqual(validReport.desktop.missingKeys, []);
      assert.deepEqual(validReport.desktop.unresolved, []);

      // 2. Unknown build keys under `["define"]:`, `['define']:`, `` [`define`]: ``, `["def" + "ine"]:`, and template concat all fail closed
      fs.writeFileSync(
        path.join(dir, "apps/server/vite.config.ts"),
        `
        const PART = "ine";
        export default {
          pack: [
            { ["define"]: { __T3CODE_BUILD_CHANNEL__: "nightly", __T3CODE_BUILD_COMP_DQ__: "1" } },
            { ['define']: { __T3CODE_BUILD_COMP_SQ__: "2" } },
            { [\`define\`]: { __T3CODE_BUILD_COMP_TPL__: "3" } },
            { ["def" + "ine"]: { __T3CODE_BUILD_COMP_CONCAT__: "4" } },
            { [\`def\${PART}\`]: { __T3CODE_BUILD_COMP_TPL_CONCAT__: "5" } },
          ],
        };
        `,
      );
      const unknownReport = checkViteConfigDefineDrift(dir, { target: "server" });
      assert.equal(unknownReport.ok, false);
      assert.deepEqual(unknownReport.server.unresolved, []);
      assert.deepEqual(unknownReport.server.unknownKeys, [
        "__T3CODE_BUILD_COMP_CONCAT__",
        "__T3CODE_BUILD_COMP_DQ__",
        "__T3CODE_BUILD_COMP_SQ__",
        "__T3CODE_BUILD_COMP_TPL_CONCAT__",
        "__T3CODE_BUILD_COMP_TPL__",
      ]);

      // 3. Unresolved spread and external call inside computed `["define"]:` fail closed
      fs.writeFileSync(
        path.join(dir, "apps/server/vite.config.ts"),
        `
        import { extDefines, buildExtDefines } from "./ext.ts";
        export default {
          pack: [
            { ["define"]: { __T3CODE_BUILD_CHANNEL__: "nightly", ...extDefines } },
            { ["def" + "ine"]: buildExtDefines() },
          ],
        };
        `,
      );
      const unresolvedReport = checkViteConfigDefineDrift(dir, { target: "server" });
      assert.equal(unresolvedReport.ok, false);
      assert.ok(unresolvedReport.server.unresolved.some((u) => u.includes("extDefines")));
      assert.ok(unresolvedReport.server.unresolved.some((u) => u.includes("buildExtDefines")));
      assert.ok(
        unresolvedReport.errors.some((e) => e.includes("Unresolved dynamic/spread define expression")),
      );
    });
  });

  it("ignores TS param, return, arrow param, and generic type spans containing [\"define\"] (Pass 2 #9)", () => {
    withTempDir((dir) => {
      fs.mkdirSync(path.join(dir, "apps/server"), { recursive: true });
      const knownServerDefines = buildKnownServerDefinesExport();

      const positiveFixtures = [
        [
          "function & method parameter type annotations",
          `
          function f1(x: { ["define"]: Record<string, string> }) { return x; }
          function f2(
            a: Record<string, { ["define"]: Record<string, string> }>,
            b?: { ["define"]: Record<string, string> },
            { c }: { c: { ["define"]: Record<string, string> } } = { c: {} as any },
            ...rest: Array<{ ["define"]: string }>
          ) { return [a, b, c, rest]; }
          function f3(cb: (a: number) => { ["define"]: Record<string, string> }) { return cb; }
          function f4(flag = a < b, cfg: { ["define"]: Record<string, string> }) { return [flag, cfg]; }
          class Helper {
            constructor(public readonly cfg: { ["define"]: Record<string, string> }) {}
            apply(x: { ["define"]: Record<string, string> }) { return x; }
          }
          const objHelper = {
            apply(x: { ["define"]: Record<string, string> }) { return x; },
          };
          `,
        ],
        [
          "function, method, and arrow return type annotations",
          `
          function r1(): { ["define"]: Record<string, string> } { return {} as any; }
          function r2(): Base & { ["define"]: Record<string, string> } { return {} as any; }
          function r3(): () => { ["define"]: Record<string, string> } { return () => ({} as any); }
          function r4(x: unknown): x is { ["define"]: Record<string, string> } { return Boolean(x); }
          declare function r5(x: { ["define"]: Record<string, string> }): { ["define"]: Record<string, string> };
          const g1 = (): { ["define"]: Record<string, string> } => ({} as any);
          const g2 = async (): Promise<{ ["define"]: Record<string, string> }> => ({} as any);
          class RetHelper {
            build(): { ["define"]: Record<string, string> } { return {} as any; }
          }
          const retObj = {
            build(): { ["define"]: Record<string, string> } { return {} as any; },
          };
          `,
        ],
        [
          "arrow parameter type annotations",
          `
          const a1 = (x: { ["define"]: Record<string, string> }) => x;
          const a2 = (x: { ["define"]: Record<string, string> }): { ["define"]: Record<string, string> } => x;
          const a3 = <T extends { ["define"]: Record<string, string> }>(
            x: { ["define"]: Record<string, string> },
          ): T => (x as T);
          const a4 = async (
            x: { ["define"]: Record<string, string> },
          ): Promise<{ ["define"]: Record<string, string> }> => x;
          const mapped = [].map((x: { ["define"]: Record<string, string> }) => x);
          `,
        ],
        [
          "generic type argument lists (ident<...>, ]<...>, new Ident<...>, nested generics)",
          `
          const gCall = foo<{ ["define"]: Record<string, string> }>(1);
          const gMap = new Map<string, { ["define"]: string }>();
          const gIdx = obj["factory"]<{ ["define"]: Record<string, string> }>(1);
          const gNested2 = foo<Array<{ ["define"]: Record<string, string> }>>(1);
          const gNested3 = foo<Record<string, Map<string, { ["define"]: string }>>>(1);
          const gMapNested = new Map<string, Record<string, { ["define"]: string }>>();
          const gSemiObj = foo<{ a: string; ["define"]: Record<string, string>; }>(1);
          `,
        ],
      ];

      for (const [label, snippet] of positiveFixtures) {
        fs.writeFileSync(
          path.join(dir, "apps/server/vite.config.ts"),
          `${snippet}\n${knownServerDefines}`,
        );
        const report = checkViteConfigDefineDrift(dir, { target: "server" });
        assert.equal(report.ok, true, `${label}: ${report.errors.join("; ")}`);
        assert.deepEqual(report.server.unknownKeys, [], label);
        assert.deepEqual(report.server.missingKeys, [], label);
        assert.deepEqual(report.server.unresolved, [], label);
      }

      // Combined fixture + typed helper function whose body still resolves through fnBindings
      fs.writeFileSync(
        path.join(dir, "apps/server/vite.config.ts"),
        `
        ${positiveFixtures.map(([, s]) => s).join("\n")}
        function buildDefines(cfg: { ["define"]: Record<string, string> }): {
          __T3CODE_BUILD_CHANNEL__: string;
        } {
          return {
            ${buildKnownServerDefineProps()}
          };
        }
        export default { pack: { define: buildDefines({} as any) } };
        `,
      );
      const combinedReport = checkViteConfigDefineDrift(dir, { target: "server" });
      assert.equal(combinedReport.ok, true, combinedReport.errors.join("; "));
      assert.deepEqual(combinedReport.server.unknownKeys, []);
      assert.deepEqual(combinedReport.server.missingKeys, []);
      assert.deepEqual(combinedReport.server.unresolved, []);
    });
  });

  it("never skips runtime default params, comparisons, ternaries, or bodies as TS type spans (Pass 2 #9)", () => {
    withTempDir((dir) => {
      fs.mkdirSync(path.join(dir, "apps/server"), { recursive: true });
      const baseKnown = `
        export default {
          pack: {
            define: {
              __T3CODE_BUILD_CHANNEL__: JSON.stringify("nightly"),
            },
          },
        };
      `;

      const negativeControls = [
        [
          "untyped default parameter value",
          `function f(x = { ["define"]: { __T3CODE_BUILD_UNKNOWN_DEFAULT__: "1" } }) { return x; }`,
          "__T3CODE_BUILD_UNKNOWN_DEFAULT__",
        ],
        [
          "default parameter value after TS parameter type annotation",
          `function f(x: { ["define"]: Record<string, string> } = { ["define"]: { __T3CODE_BUILD_UNKNOWN_TYPED_DEFAULT__: "1" } }) { return x; }`,
          "__T3CODE_BUILD_UNKNOWN_TYPED_DEFAULT__",
        ],
        [
          "default parameter value with tight >= after generic param type",
          `function f(x: Record<string, { ["define"]: string }>={ ["define"]: { __T3CODE_BUILD_UNKNOWN_TIGHT_EQ__: "1" } }) { return x; }`,
          "__T3CODE_BUILD_UNKNOWN_TIGHT_EQ__",
        ],
        [
          "arrow default parameter value",
          `const g = (x = { ["define"]: { __T3CODE_BUILD_UNKNOWN_ARROW_DEFAULT__: "1" } }) => x;`,
          "__T3CODE_BUILD_UNKNOWN_ARROW_DEFAULT__",
        ],
        [
          "destructured default value before TS type annotation",
          `function f({ a = { ["define"]: { __T3CODE_BUILD_UNKNOWN_DESTRUCT_DEFAULT__: "1" } } }: { a?: { ["define"]: Record<string, string> } }) { return a; }`,
          "__T3CODE_BUILD_UNKNOWN_DESTRUCT_DEFAULT__",
        ],
        [
          "comparison a < b && { [\"define\"]: ... } with later >",
          `const cmp = a < b && { ["define"]: { __T3CODE_BUILD_UNKNOWN_CMP_AND__: "1" } }; const later = c > (d);`,
          "__T3CODE_BUILD_UNKNOWN_CMP_AND__",
        ],
        [
          "comparison a < b && { [\"define\"]: ... } && c > (d) on same line",
          `const cmp2 = a < b && { ["define"]: { __T3CODE_BUILD_UNKNOWN_CMP_INLINE__: "1" } } && c > (d);`,
          "__T3CODE_BUILD_UNKNOWN_CMP_INLINE__",
        ],
        [
          "comparison ternary a < b ? { [\"define\"]: ... } : c > (d)",
          `const cmp3 = a < b ? { ["define"]: { __T3CODE_BUILD_UNKNOWN_CMP_TERNARY__: "1" } } : c > (d);`,
          "__T3CODE_BUILD_UNKNOWN_CMP_TERNARY__",
        ],
        [
          "outer ternary cond ? a < b : { [\"define\"]: ... } > (d)",
          `const cmp4 = cond ? a < b : { ["define"]: { __T3CODE_BUILD_UNKNOWN_TERNARY_LT__: "1" } } > (d);`,
          "__T3CODE_BUILD_UNKNOWN_TERNARY_LT__",
        ],
        [
          "ASI-separated comparison a < b followed by runtime [\"define\"] and c > (d)",
          `const cmp5 = a < b\nconst o = { ["define"]: { __T3CODE_BUILD_UNKNOWN_CMP_ASI__: "1" } }\nconst z = c > (d)`,
          "__T3CODE_BUILD_UNKNOWN_CMP_ASI__",
        ],
        [
          "ternary after call foo() : { [\"define\"]: ... }",
          `const t1 = cond ? foo() : { ["define"]: { __T3CODE_BUILD_UNKNOWN_TERNARY_CALL__: "1" } };`,
          "__T3CODE_BUILD_UNKNOWN_TERNARY_CALL__",
        ],
        [
          "ternary after paren (a) : { [\"define\"]: ... }",
          `const t2 = cond ? (a) : { ["define"]: { __T3CODE_BUILD_UNKNOWN_TERNARY_PAREN__: "1" } };`,
          "__T3CODE_BUILD_UNKNOWN_TERNARY_PAREN__",
        ],
        [
          "ternary (a) : (b = { [\"define\"]: ... }) => b",
          `const t3 = cond ? (a) : (b = { ["define"]: { __T3CODE_BUILD_UNKNOWN_TERNARY_ARROW__: "1" } }) => b;`,
          "__T3CODE_BUILD_UNKNOWN_TERNARY_ARROW__",
        ],
        [
          "runtime function body after TS return type",
          `function fBody(): { ["define"]: Record<string, string> } { return { ["define"]: { __T3CODE_BUILD_UNKNOWN_FN_BODY__: "1" } }; }`,
          "__T3CODE_BUILD_UNKNOWN_FN_BODY__",
        ],
        [
          "runtime arrow body after TS return type",
          `const gBody = (): { ["define"]: Record<string, string> } => ({ ["define"]: { __T3CODE_BUILD_UNKNOWN_ARROW_BODY__: "1" } });`,
          "__T3CODE_BUILD_UNKNOWN_ARROW_BODY__",
        ],
        [
          "runtime call argument after generic type argument list",
          `foo<{ ["define"]: Record<string, string> }>({ ["define"]: { __T3CODE_BUILD_UNKNOWN_GENERIC_ARG__: "1" } });`,
          "__T3CODE_BUILD_UNKNOWN_GENERIC_ARG__",
        ],
        [
          "direct runtime [\"define\"] property",
          `const runtimeObj = { ["define"]: { __T3CODE_BUILD_UNKNOWN_RUNTIME__: "1" } };`,
          "__T3CODE_BUILD_UNKNOWN_RUNTIME__",
        ],
      ];

      for (const [label, snippet, expectedKey] of negativeControls) {
        fs.writeFileSync(
          path.join(dir, "apps/server/vite.config.ts"),
          `${snippet}\n${baseKnown}`,
        );
        const report = checkViteConfigDefineDrift(dir, { target: "server" });
        assert.equal(report.ok, false, `Expected failure for ${label}`);
        assert.deepEqual(report.server.unresolved, [], `Unexpected unresolved for ${label}`);
        assert.deepEqual(report.server.unknownKeys, [expectedKey], `Unexpected keys for ${label}`);
      }
    });
  });

  it("ignores TS class field type annotations across class forms while keeping methods working seamlessly", () => {
    withTempDir((dir) => {
      fs.mkdirSync(path.join(dir, "apps/server"), { recursive: true });
      const knownServerDefines = buildKnownServerDefinesExport();

      const positiveClassFixtures = [
        [
          "basic class field type annotation",
          `class Foo { cfg: { ["define"]: Record<string, string> }; }`,
        ],
        [
          "export abstract class with modifier combos, optional ?, definite !, and valid initializers",
          `
          export abstract class Bar {
            private static readonly cfg?: { ["define"]: Record<string, string> };
            x!: { ["define"]: Record<string, string> } = { ["define"]: {} } as any;
            y!: { ["define"]: string } = {} as any;
            protected override accessor acc: { ["define"]: string } = {} as any;
            abstract get current(): { ["define"]: Record<string, string> };
            abstract load(input: { ["define"]: Record<string, string> }): { ["define"]: string };
          }
          `,
        ],
        [
          "declare class and ASI-separated ambient fields & methods",
          `
          declare class AmbientCfg {
            public readonly cfg: { ["define"]: Record<string, string> }
            declare opt?: { ["define"]: string }
            resolve(x: { ["define"]: Record<string, string> }): { ["define"]: Record<string, string> }
            next: { ["define"]: string }
          }
          `,
        ],
        [
          "anonymous class expressions, generics, extends, and implements clauses",
          `
          const Anon = class {
            cfg: { ["define"]: Record<string, string> };
          };
          const AnonExt = class extends Base<{ ["define"]: Record<string, string> }>
            implements IFoo<{ ["define"]: Record<string, string> }>, IBar {
            cfg: { ["define"]: Record<string, string> };
          };
          class GenericCls<T extends { ["define"]: string } = { ["define"]: string }> {
            cfg: T | { ["define"]: Record<string, string> };
          }
          `,
        ],
        [
          "quoted, computed, #private, numeric, index-signature, modifier-named, and define-named type-only fields",
          `
          class SpecialNames {
            ["cfg"]: { ["define"]: string };
            "quoted": { ["define"]: Record<string, string> };
            'single': { ["define"]: Record<string, string> };
            #priv: { ["define"]: Record<string, string> };
            0: { ["define"]: string };
            readonly [key: string]: { ["define"]: Record<string, string> };
            readonly: { ["define"]: string };
            public readonly: { ["define"]: string };
            define: Record<string, string>;
            ["define"]: { ["define"]: Record<string, string> };
          }
          `,
        ],
        [
          "ASI class fields, multiline unions/intersections, nested classes, and methods alongside fields",
          `
          class Combo {
            first:
              | { ["define"]: Record<string, string> }
              | { extra: string }
            second: Record<string, { ["define"]: string }>
            #privMethod(a: { ["define"]: Record<string, string> }): { ["define"]: Record<string, string> } {
              return a;
            }
            build<T extends { ["define"]: string }>(
              cfg: { ["define"]: Record<string, string> },
            ): { ["define"]: Record<string, string> } {
              const Inner = class {
                nestedCfg: { ["define"]: Record<string, string> };
              };
              return cfg;
            }
            cb: (a: { ["define"]: string }) => { ["define"]: string } = (
              b: { ["define"]: string },
            ): { ["define"]: string } => b
            afterAs = {} as Record<string, string>
            trailing: { ["define"]: Record<string, string> }
          }
          `,
        ],
      ];

      for (const [label, snippet] of positiveClassFixtures) {
        fs.writeFileSync(
          path.join(dir, "apps/server/vite.config.ts"),
          `${snippet}\n${knownServerDefines}`,
        );
        const report = checkViteConfigDefineDrift(dir, { target: "server" });
        assert.equal(report.ok, true, `${label}: ${report.errors.join("; ")}`);
        assert.deepEqual(report.server.unknownKeys, [], label);
        assert.deepEqual(report.server.missingKeys, [], label);
        assert.deepEqual(report.server.unresolved, [], label);
      }
    });
  });

  it("never swallows class field runtime initializers, [\"define\"] fields, method bodies, or ternaries", () => {
    withTempDir((dir) => {
      fs.mkdirSync(path.join(dir, "apps/server"), { recursive: true });
      const baseKnown = `
        export default {
          pack: {
            define: {
              __T3CODE_BUILD_CHANNEL__: JSON.stringify("nightly"),
            },
          },
        };
      `;

      const negativeClassControls = [
        [
          "untyped class field initializer",
          `class Foo { cfg = { ["define"]: { __T3CODE_BUILD_UNKNOWN_CLASS_INIT__: "1" } }; }`,
          "__T3CODE_BUILD_UNKNOWN_CLASS_INIT__",
        ],
        [
          "typed class field initializer (`cfg: unknown = ...`)",
          `class Foo { cfg: unknown = { ["define"]: { __T3CODE_BUILD_UNKNOWN_CLASS_TYPED_INIT__: "1" } }; }`,
          "__T3CODE_BUILD_UNKNOWN_CLASS_TYPED_INIT__",
        ],
        [
          "computed `[\"define\"] = { ... }` class field",
          `class Foo { ["define"] = { __T3CODE_BUILD_UNKNOWN_CLASS_COMPUTED_DEFINE__: "1" }; }`,
          "__T3CODE_BUILD_UNKNOWN_CLASS_COMPUTED_DEFINE__",
        ],
        [
          "direct `define = { ... }` class field",
          `class Foo { define = { __T3CODE_BUILD_UNKNOWN_CLASS_DIRECT_DEFINE__: "1" }; }`,
          "__T3CODE_BUILD_UNKNOWN_CLASS_DIRECT_DEFINE__",
        ],
        [
          "typed computed `[\"define\"]: Record<string, string> = { ... }` class field",
          `class Foo { ["define"]: Record<string, string> = { __T3CODE_BUILD_UNKNOWN_CLASS_TYPED_DEFINE__: "1" }; }`,
          "__T3CODE_BUILD_UNKNOWN_CLASS_TYPED_DEFINE__",
        ],
        [
          "class field initializer after object type annotation containing [\"define\"]",
          `class Foo { cfg: { ["define"]: Record<string, string> } = { ["define"]: { __T3CODE_BUILD_UNKNOWN_CLASS_AFTER_OBJ_TYPE__: "1" } }; }`,
          "__T3CODE_BUILD_UNKNOWN_CLASS_AFTER_OBJ_TYPE__",
        ],
        [
          "class field initializer with tight >= after generic type annotation",
          `class Foo { cfg: Record<string, { ["define"]: string }>={ ["define"]: { __T3CODE_BUILD_UNKNOWN_CLASS_TIGHT_EQ__: "1" } }; }`,
          "__T3CODE_BUILD_UNKNOWN_CLASS_TIGHT_EQ__",
        ],
        [
          "ASI class field followed by computed [\"define\"] = { ... } without semicolon",
          `class Foo {\n  a: Record<string, string>\n  ["define"] = { __T3CODE_BUILD_UNKNOWN_CLASS_ASI_DEFINE__: "1" }\n}`,
          "__T3CODE_BUILD_UNKNOWN_CLASS_ASI_DEFINE__",
        ],
        [
          "ASI class field ending with `as Type` followed by runtime initializer",
          `class Foo {\n  a = {} as Record<string, string>\n  b = { ["define"]: { __T3CODE_BUILD_UNKNOWN_CLASS_ASI_AFTER_AS__: "1" } }\n}`,
          "__T3CODE_BUILD_UNKNOWN_CLASS_ASI_AFTER_AS__",
        ],
        [
          "ternary inside class field initializer",
          `class Foo { cfg: unknown = cond ? obj : { ["define"]: { __T3CODE_BUILD_UNKNOWN_CLASS_INIT_TERNARY__: "1" } }; }`,
          "__T3CODE_BUILD_UNKNOWN_CLASS_INIT_TERNARY__",
        ],
        [
          "ternary inside class method body alongside class fields",
          `class Foo { cfg: { ["define"]: string }; build(cond: boolean): { ["define"]: string } { return cond ? obj : { ["define"]: { __T3CODE_BUILD_UNKNOWN_CLASS_METHOD_TERNARY__: "1" } }; } }`,
          "__T3CODE_BUILD_UNKNOWN_CLASS_METHOD_TERNARY__",
        ],
        [
          "runtime object literal inside static initialization block",
          `class Foo { static { const o = { ["define"]: { __T3CODE_BUILD_UNKNOWN_CLASS_STATIC_BLOCK__: "1" } }; } }`,
          "__T3CODE_BUILD_UNKNOWN_CLASS_STATIC_BLOCK__",
        ],
        [
          "runtime expression inside computed class field key",
          `class Foo { [computeKey({ ["define"]: { __T3CODE_BUILD_UNKNOWN_CLASS_COMP_KEY__: "1" } })]: { ["define"]: string }; }`,
          "__T3CODE_BUILD_UNKNOWN_CLASS_COMP_KEY__",
        ],
        [
          "runtime object literal inside extends mixin call",
          `class Foo extends mixin({ ["define"]: { __T3CODE_BUILD_UNKNOWN_CLASS_EXTENDS__: "1" } }) { cfg: { ["define"]: string }; }`,
          "__T3CODE_BUILD_UNKNOWN_CLASS_EXTENDS__",
        ],
        [
          "nested class runtime initializer inside method body",
          `class Outer { cfg: { ["define"]: string }; make() { return class Inner { bad = { ["define"]: { __T3CODE_BUILD_UNKNOWN_NESTED_CLASS__: "1" } }; }; } }`,
          "__T3CODE_BUILD_UNKNOWN_NESTED_CLASS__",
        ],
      ];

      for (const [label, snippet, expectedKey] of negativeClassControls) {
        fs.writeFileSync(
          path.join(dir, "apps/server/vite.config.ts"),
          `${snippet}\n${baseKnown}`,
        );
        const report = checkViteConfigDefineDrift(dir, { target: "server" });
        assert.equal(report.ok, false, `Expected failure for ${label}`);
        assert.deepEqual(report.server.unresolved, [], `Unexpected unresolved for ${label}`);
        assert.deepEqual(report.server.unknownKeys, [expectedKey], `Unexpected keys for ${label}`);
      }

      // Runtime decorators fail closed (unresolved > 0) while STILL extracting nested define keys (Review 16 #6)
      fs.writeFileSync(
        path.join(dir, "apps/server/vite.config.ts"),
        `class Foo { @dec({ ["define"]: { __T3CODE_BUILD_UNKNOWN_CLASS_DECORATOR__: "1" } }) cfg: { ["define"]: string }; }\n${baseKnown}`,
      );
      const decReport = checkViteConfigDefineDrift(dir, { target: "server" });
      assert.equal(decReport.ok, false, "Expected failure for runtime object literal inside decorator argument");
      assert.deepEqual(decReport.server.unknownKeys, ["__T3CODE_BUILD_UNKNOWN_CLASS_DECORATOR__"]);
      assert.ok(decReport.server.unresolved.length > 0, "Expected unresolved for runtime decorator");

      // Runtime non-object ["define"]: "ok" in a definite-assigned field initializer MUST fail closed as unresolved
      fs.writeFileSync(
        path.join(dir, "apps/server/vite.config.ts"),
        `
        export abstract class Bar {
          private static readonly cfg?: { ["define"]: Record<string, string> };
          x!: { ["define"]: string } = { ["define"]: "ok" } as any;
        }
        ${baseKnown}
        `,
      );
      const nonObjInitReport = checkViteConfigDefineDrift(dir, { target: "server" });
      assert.equal(nonObjInitReport.ok, false, "Expected runtime [\"define\"]: \"ok\" initializer to fail closed");
      assert.ok(
        nonObjInitReport.server.unresolved.some((u) => u.includes('"ok"')),
        `Expected unresolved define expression for "ok", got: ${JSON.stringify(nonObjInitReport.server.unresolved)}`,
      );
    });
  });

  it("ignores old-style <T>expr type assertions containing [\"define\"] while catching binary comparisons and cast runtime objects", () => {
    withTempDir((dir) => {
      fs.mkdirSync(path.join(dir, "apps/server"), { recursive: true });
      const knownServerDefines = buildKnownServerDefinesExport();

      const positiveCastFixtures = [
        [
          "basic old-style <{ [\"define\"]: Record<string, string> }>expr cast",
          `const y = <{ ["define"]: Record<string, string> }>x;`,
        ],
        [
          "cast at start of file and inside parens/calls/arrays/objects/ternaries/logical/template",
          `
          <{ ["define"]: Record<string, string> }>x;
          const a = (<{ ["define"]: Record<string, string> }>x);
          const b = <{ ["define"]: Record<string, string> }>(x);
          const c = <{ ["define"]: Record<string, string> }>((p: { ["define"]: string }) => p);
          const arr = [<{ ["define"]: Record<string, string> }>x, <{ ["define"]: string }>y];
          const obj = { cfg: <{ ["define"]: Record<string, string> }>x };
          const tern = cond ? <{ ["define"]: Record<string, string> }>a : <{ ["define"]: string }>b;
          const logic = a && <{ ["define"]: string }>b || <{ ["define"]: string }>c ?? <{ ["define"]: string }>d;
          const arrow = () => <{ ["define"]: Record<string, string> }>x;
          const tpl = \`\${<{ ["define"]: Record<string, string> }>x}\`;
          `,
        ],
        [
          "cast after keywords (return/throw/await/yield/typeof/void/delete/for..of) and unary ops",
          `
          async function fn(p: unknown, items: unknown[]) {
            const u1 = !<{ ["define"]: Record<string, string> }>p;
            const u2 = !!<{ ["define"]: Record<string, string> }>p;
            const u3 = +<{ ["define"]: string }>p;
            const u4 = -<{ ["define"]: string }>p;
            const u5 = ~<{ ["define"]: string }>p;
            const k1 = await <{ ["define"]: Record<string, string> }>p;
            const k2 = typeof <{ ["define"]: string }>p;
            const k3 = void <{ ["define"]: string }>p;
            const k4 = delete <{ ["define"]: string }>p;
            for (const item of <Array<{ ["define"]: Record<string, string> }>>items) { void item; }
            if (cond) throw <{ ["define"]: string }>p;
            return <{ ["define"]: Record<string, string> }>p;
          }
          function* gen(p: unknown) { yield <{ ["define"]: string }>p; }
          `,
        ],
        [
          "chained casts, nested generic >>, unary/primary cast targets, default param, and generic arrow coexistence",
          `
          const c1 = <unknown><{ ["define"]: Record<string, string> }>x;
          const c2 = <Record<string, { ["define"]: string }>><{ ["define"]: string }>x;
          const c3 = <{ ["define"]: string }>!x;
          const c4 = <{ ["define"]: string }>++x;
          const c5 = <{ ["define"]: string }>"str";
          const c6 = <{ ["define"]: string }>\`tpl\`;
          const c7 = <{ ["define"]: string }>123;
          const c8 = <{ ["define"]: string }>/re/g;
          const c9 = <{ ["define"]: string }>[1];
          const c10 = <{ ["define"]: string }>{ a: 1 };
          function withDef(a = <Record<string, { ["define"]: string }>>x, b: { ["define"]: Record<string, string> }) {
            return [a, b];
          }
          const genArrow = <T extends { ["define"]: Record<string, string> }>(v: T): T => v;
          class CastCls {
            field = <{ ["define"]: Record<string, string> }>x
            typed: { ["define"]: Record<string, string> }
            method() { return <{ ["define"]: Record<string, string> }>this.field; }
          }
          `,
        ],
        [
          "old-style casts with readonly/keyof/typeof/unique modifiers, arrays/tuples, and union/intersection/parenthesized types",
          `
          const r1 = <readonly { ["define"]: string }[]>x;
          const r2 = <readonly ({ ["define"]: string } | { other: number })[]>x;
          const r3 = <readonly [string, { ["define"]: string }]>x;
          const r4 = <keyof { ["define"]: string }>x;
          const r5 = <keyof readonly { ["define"]: string }[]>x;
          const r6 = <typeof obj & { ["define"]: string }>x;
          const r7 = <typeof obj[number] | { ["define"]: string }>x;
          const r8 = <unique symbol | readonly { ["define"]: string }[]>x;
          const r9 = <({ ["define"]: string } & { other: number })[]>x;
          const r10 = <Record<string, readonly { ["define"]: string }[]>>x;
          const r11 = (a < b) && <readonly { ["define"]: string }[]>x;
          function retReadonly(): readonly { ["define"]: string }[] { return []; }
          const asReadonly = x as readonly { ["define"]: string }[];
          const satReadonly = x satisfies readonly { ["define"]: string }[];
          const asFn = x as () => { ["define"]: string };
          const asKeyof = x as keyof { ["define"]: string };
          `,
        ],
      ];

      for (const [label, snippet] of positiveCastFixtures) {
        fs.writeFileSync(
          path.join(dir, "apps/server/vite.config.ts"),
          `${snippet}\n${knownServerDefines}`,
        );
        const report = checkViteConfigDefineDrift(dir, { target: "server" });
        assert.equal(report.ok, true, `${label}: ${report.errors.join("; ")}`);
        assert.deepEqual(report.server.unknownKeys, [], label);
        assert.deepEqual(report.server.missingKeys, [], label);
        assert.deepEqual(report.server.unresolved, [], label);
      }

      const baseKnown = `
        export default {
          pack: {
            define: {
              __T3CODE_BUILD_CHANNEL__: JSON.stringify("nightly"),
            },
          },
        };
      `;

      const negativeCastControls = [
        [
          "binary comparison a < b && { [\"define\"]: { UNKNOWN } }",
          `const cmp = a < b && { ["define"]: { __T3CODE_BUILD_UNKNOWN_CAST_CMP__: "1" } };`,
          "__T3CODE_BUILD_UNKNOWN_CAST_CMP__",
        ],
        [
          "runtime object literal cast <{ [\"define\"]: ... }>{ [\"define\"]: { UNKNOWN } }",
          `const y = <{ ["define"]: Record<string, string> }>{ ["define"]: { __T3CODE_BUILD_UNKNOWN_CAST_RUNTIME_OBJ__: "1" } };`,
          "__T3CODE_BUILD_UNKNOWN_CAST_RUNTIME_OBJ__",
        ],
        [
          "parenthesized runtime object cast <{ [\"define\"]: ... }>({ [\"define\"]: { UNKNOWN } })",
          `const y = <{ ["define"]: Record<string, string> }>({ ["define"]: { __T3CODE_BUILD_UNKNOWN_CAST_PAREN_OBJ__: "1" } });`,
          "__T3CODE_BUILD_UNKNOWN_CAST_PAREN_OBJ__",
        ],
        [
          "chained cast of runtime object",
          `const y = <{ ["define"]: string }><unknown>{ ["define"]: { __T3CODE_BUILD_UNKNOWN_CAST_CHAIN_OBJ__: "1" } };`,
          "__T3CODE_BUILD_UNKNOWN_CAST_CHAIN_OBJ__",
        ],
        [
          "const assertion <const>{ [\"define\"]: { UNKNOWN } }",
          `const y = <const>{ ["define"]: { __T3CODE_BUILD_UNKNOWN_CAST_CONST__: "1" } };`,
          "__T3CODE_BUILD_UNKNOWN_CAST_CONST__",
        ],
        [
          "postfix non-null assertion foo! < { [\"define\"]: { UNKNOWN } } > x",
          `const b = foo! < { ["define"]: { __T3CODE_BUILD_UNKNOWN_CAST_NONNULL__: "1" } } > x;`,
          "__T3CODE_BUILD_UNKNOWN_CAST_NONNULL__",
        ],
        [
          "object literal comparison {} < { [\"define\"]: { UNKNOWN } } > x",
          `const b = {} < { ["define"]: { __T3CODE_BUILD_UNKNOWN_CAST_BRACE__: "1" } } > x;`,
          "__T3CODE_BUILD_UNKNOWN_CAST_BRACE__",
        ],
        [
          "parenthesized comparison (a) < { [\"define\"]: { UNKNOWN } } > x",
          `const b = (a) < { ["define"]: { __T3CODE_BUILD_UNKNOWN_CAST_PAREN__: "1" } } > x;`,
          "__T3CODE_BUILD_UNKNOWN_CAST_PAREN__",
        ],
        [
          "number comparison 1 < { [\"define\"]: { UNKNOWN } } > x",
          `const b = 1 < { ["define"]: { __T3CODE_BUILD_UNKNOWN_CAST_NUM__: "1" } } > x;`,
          "__T3CODE_BUILD_UNKNOWN_CAST_NUM__",
        ],
        [
          "postfix increment comparison a++ < { [\"define\"]: { UNKNOWN } } > x",
          `const b = a++ < { ["define"]: { __T3CODE_BUILD_UNKNOWN_CAST_INC__: "1" } } > x;`,
          "__T3CODE_BUILD_UNKNOWN_CAST_INC__",
        ],
        [
          "property access obj.return < { [\"define\"]: { UNKNOWN } } > x",
          `const b = obj.return < { ["define"]: { __T3CODE_BUILD_UNKNOWN_CAST_PROP__: "1" } } > x;`,
          "__T3CODE_BUILD_UNKNOWN_CAST_PROP__",
        ],
        [
          "identifier of < { [\"define\"]: { UNKNOWN } } > x outside for..of",
          `const b = of < { ["define"]: { __T3CODE_BUILD_UNKNOWN_CAST_OF__: "1" } } > x;`,
          "__T3CODE_BUILD_UNKNOWN_CAST_OF__",
        ],
        [
          "identifier async < { [\"define\"]: { UNKNOWN } } > x",
          `const b = async < { ["define"]: { __T3CODE_BUILD_UNKNOWN_CAST_ASYNC__: "1" } } > x;`,
          "__T3CODE_BUILD_UNKNOWN_CAST_ASYNC__",
        ],
        [
          "old-style cast <{ [\"define\"]: { UNKNOWN } }>({ [\"define\"]: { UNKNOWN } }) audits runtime operand",
          `const y = <{ ["define"]: { __T3CODE_BUILD_UNKNOWN_TYPE_ONLY__: "1" } }>({ ["define"]: { __T3CODE_BUILD_UNKNOWN_CAST_SAME_RUNTIME__: "1" } });`,
          "__T3CODE_BUILD_UNKNOWN_CAST_SAME_RUNTIME__",
        ],
        [
          "old-style <readonly { [\"define\"]: string }[]>({ [\"define\"]: { UNKNOWN } }) audits runtime operand",
          `const y = <readonly { ["define"]: string }[]>({ ["define"]: { __T3CODE_BUILD_UNKNOWN_CAST_READONLY_OBJ__: "1" } });`,
          "__T3CODE_BUILD_UNKNOWN_CAST_READONLY_OBJ__",
        ],
        [
          "old-style <readonly { [\"define\"]: string }[]>[{ [\"define\"]: { UNKNOWN } }] audits runtime array element",
          `const y = <readonly { ["define"]: string }[]>[{ ["define"]: { __T3CODE_BUILD_UNKNOWN_CAST_READONLY_ARR__: "1" } }];`,
          "__T3CODE_BUILD_UNKNOWN_CAST_READONLY_ARR__",
        ],
        [
          "old-style <keyof { [\"define\"]: string } | { [\"define\"]: string }>({ ... }) audits runtime operand",
          `const y = <keyof { ["define"]: string } | { ["define"]: string }>({ ["define"]: { __T3CODE_BUILD_UNKNOWN_CAST_KEYOF_OBJ__: "1" } });`,
          "__T3CODE_BUILD_UNKNOWN_CAST_KEYOF_OBJ__",
        ],
        [
          "binary comparison a < readonly && { [\"define\"]: { UNKNOWN } }",
          `const cmp = a < readonly && { ["define"]: { __T3CODE_BUILD_UNKNOWN_CAST_READONLY_CMP__: "1" } };`,
          "__T3CODE_BUILD_UNKNOWN_CAST_READONLY_CMP__",
        ],
        [
          "binary comparison readonly < { [\"define\"]: { UNKNOWN } } > x",
          `const cmp = readonly < { ["define"]: { __T3CODE_BUILD_UNKNOWN_CAST_READONLY_LT__: "1" } } > x;`,
          "__T3CODE_BUILD_UNKNOWN_CAST_READONLY_LT__",
        ],
        [
          "binary comparison a < { [\"define\"]: { UNKNOWN } } >\\n + x (newline + keeps comparison)",
          `const cmp = a < { ["define"]: { __T3CODE_BUILD_UNKNOWN_CAST_NL_PLUS__: "1" } } >\n + x;`,
          "__T3CODE_BUILD_UNKNOWN_CAST_NL_PLUS__",
        ],
      ];

      for (const [label, snippet, expectedKey] of negativeCastControls) {
        fs.writeFileSync(
          path.join(dir, "apps/server/vite.config.ts"),
          `${snippet}\n${baseKnown}`,
        );
        const report = checkViteConfigDefineDrift(dir, { target: "server" });
        assert.equal(report.ok, false, `Expected failure for ${label}`);
        assert.deepEqual(report.server.unresolved, [], `Unexpected unresolved for ${label}`);
        assert.deepEqual(report.server.unknownKeys, [expectedKey], `Unexpected keys for ${label}`);
      }
    });
  });

  it("matches TypeScript grammar for ASI-unterminated class fields followed by [\"define\"] while catching real [\"define\"] members", () => {
    withTempDir((dir) => {
      fs.mkdirSync(path.join(dir, "apps/server"), { recursive: true });
      const knownServerDefines = buildKnownServerDefinesExport();

      const positiveAsiFixtures = [
        [
          "unterminated x = 1\\n[\"other\"] = { ... } parses as bracket indexing 1[\"other\"] = ... in JS/TS",
          `class Foo {\n  x = 1\n  ["other"] = { __T3CODE_BUILD_VERSION__: "1" }\n  y: { ["define"]: Record<string, string> };\n}`,
        ],
        [
          "unterminated x = obj\\n[\"other\"] = someVar parses as bracket indexing obj[\"other\"] = someVar",
          `class Foo {\n  x = obj\n  ["other"] = someVar\n  y: { ["define"]: Record<string, string> };\n}`,
        ],
        [
          "unterminated x = \"a\"\\n[\"other\"] = \"b\" parses as bracket indexing",
          `class Foo {\n  x = "a"\n  ["other"] = "b"\n  y: { ["define"]: Record<string, string> };\n}`,
        ],
        [
          "unterminated x = { f: () => {} }\\n[\"other\"] = someVar followed by typed member",
          `class Foo {\n  x = { f: () => {} }\n  ["other"] = someVar\n  y: { ["define"]: Record<string, string> }\n}`,
        ],
        [
          "unterminated x = () => 1\\n[\"other\"] = someVar followed by typed member",
          `class Foo {\n  x = () => 1\n  ["other"] = someVar\n  y: { ["define"]: Record<string, string> }\n}`,
        ],
        [
          "ASI type-only x: number\\n[\"define\"]: Record<string, string>;",
          `class Foo {\n  x: number\n  ["define"]: Record<string, string>;\n}`,
        ],
        [
          "ASI type-only x: number\\n[\"define\"]: { [\"define\"]: Record<string, string> };",
          `class Foo {\n  x: number\n  ["define"]: { ["define"]: Record<string, string> };\n}`,
        ],
        [
          "ASI block-body arrow, postfix ++, and `as` followed by type-only [\"define\"] member",
          `
          class Foo {
            a = () => {}
            ["define"]: { ["define"]: Record<string, string> }
          }
          class Bar {
            a = n++
            ["define"]: { ["define"]: Record<string, string> }
          }
          class Baz {
            a = obj as any
            ["define"]: { ["define"]: Record<string, string> }
          }
          `,
        ],
        [
          "ASI class field named `as` after unterminated initializer (`as` forbids preceding line break)",
          `class Foo {\n  x = 1\n  as\n  y: { ["define"]: Record<string, string> }\n}`,
        ],
        [
          "ASI `as () => void` / `satisfies () => void` followed by type-only member",
          `
          class FnAs {
            x = a as () => void
            ["define"]: { ["define"]: Record<string, string> }
          }
          class FnSat {
            x = a satisfies () => void
            y: { ["define"]: Record<string, string> }
          }
          `,
        ],
        [
          "TS instantiation expression `x = f<number>` followed by newline + `[\"other\"] = someVar` (1 member in TS 6.0.3) or typed field (2 members)",
          `
          class InstIndex {
            x = f<number>
            ["other"] = someVar
            y: { ["define"]: Record<string, string> }
          }
          class InstTypeArgIndex {
            x = f<{ ["define"]: string }>
            ["other"] = someVar
            y: { ["define"]: Record<string, string> };
          }
          class InstThenTyped {
            x = f<number>
            y: { ["define"]: Record<string, string> }
          }
          class InstNestedThenTyped {
            x = f<Array<number>>
            y: { ["define"]: Record<string, string> }
          }
          class InstObjArgThenNext {
            x = f<{ ["define"]: string }>
            y = 1;
          }
          `,
        ],
        [
          "bare `type` field followed by type-only `[\"define\"]` member",
          `class BareType {\n  type\n  ["define"]: { ["define"]: Record<string, string> };\n}`,
        ],
      ];

      for (const [label, snippet] of positiveAsiFixtures) {
        fs.writeFileSync(
          path.join(dir, "apps/server/vite.config.ts"),
          `${snippet}\n${knownServerDefines}`,
        );
        const report = checkViteConfigDefineDrift(dir, { target: "server" });
        assert.equal(report.ok, true, `${label}: ${report.errors.join("; ")}`);
        assert.deepEqual(report.server.unknownKeys, [], label);
        assert.deepEqual(report.server.missingKeys, [], label);
        assert.deepEqual(report.server.unresolved, [], label);
      }

      const baseKnown = `
        export default {
          pack: {
            define: {
              __T3CODE_BUILD_CHANNEL__: JSON.stringify("nightly"),
            },
          },
        };
      `;

      const negativeAsiControls = [
        [
          "ASI type-only x: string\\n[\"define\"] = { UNKNOWN }",
          `class Foo {\n  x: string\n  ["define"] = { __T3CODE_BUILD_UNKNOWN_ASI_TYPED__: "1" };\n}`,
          "__T3CODE_BUILD_UNKNOWN_ASI_TYPED__",
        ],
        [
          "semicolon-terminated x = 1;\\n[\"define\"] = { UNKNOWN }",
          `class Foo {\n  x = 1;\n  ["define"] = { __T3CODE_BUILD_UNKNOWN_ASI_SEMI__: "1" };\n}`,
          "__T3CODE_BUILD_UNKNOWN_ASI_SEMI__",
        ],
        [
          "uninitialized x\\n[\"define\"] = { UNKNOWN }",
          `class Foo {\n  x\n  ["define"] = { __T3CODE_BUILD_UNKNOWN_ASI_BARE__: "1" };\n}`,
          "__T3CODE_BUILD_UNKNOWN_ASI_BARE__",
        ],
        [
          "block-body arrow x = () => {}\\n[\"define\"] = { UNKNOWN }",
          `class Foo {\n  x = () => {}\n  ["define"] = { __T3CODE_BUILD_UNKNOWN_ASI_ARROW_BLK__: "1" };\n}`,
          "__T3CODE_BUILD_UNKNOWN_ASI_ARROW_BLK__",
        ],
        [
          "async block-body arrow x = async () => {}\\n[\"define\"] = { UNKNOWN }",
          `class Foo {\n  x = async () => {}\n  ["define"] = { __T3CODE_BUILD_UNKNOWN_ASI_ASYNC_ARROW__: "1" };\n}`,
          "__T3CODE_BUILD_UNKNOWN_ASI_ASYNC_ARROW__",
        ],
        [
          "postfix ++ x = n++\\n[\"define\"] = { UNKNOWN }",
          `class Foo {\n  x = n++\n  ["define"] = { __T3CODE_BUILD_UNKNOWN_ASI_INC__: "1" };\n}`,
          "__T3CODE_BUILD_UNKNOWN_ASI_INC__",
        ],
        [
          "postfix -- x = n--\\n[\"define\"] = { UNKNOWN }",
          `class Foo {\n  x = n--\n  ["define"] = { __T3CODE_BUILD_UNKNOWN_ASI_DEC__: "1" };\n}`,
          "__T3CODE_BUILD_UNKNOWN_ASI_DEC__",
        ],
        [
          "`as Type` x = obj as any\\n[\"define\"] = { UNKNOWN }",
          `class Foo {\n  x = obj as any\n  ["define"] = { __T3CODE_BUILD_UNKNOWN_ASI_AS__: "1" };\n}`,
          "__T3CODE_BUILD_UNKNOWN_ASI_AS__",
        ],
        [
          "`as const` x = obj as const\\n[\"define\"] = { UNKNOWN }",
          `class Foo {\n  x = obj as const\n  ["define"] = { __T3CODE_BUILD_UNKNOWN_ASI_AS_CONST__: "1" };\n}`,
          "__T3CODE_BUILD_UNKNOWN_ASI_AS_CONST__",
        ],
        [
          "`satisfies Type` x = obj satisfies Foo\\n[\"define\"] = { UNKNOWN }",
          `class Foo {\n  x = obj satisfies Foo\n  ["define"] = { __T3CODE_BUILD_UNKNOWN_ASI_SAT__: "1" };\n}`,
          "__T3CODE_BUILD_UNKNOWN_ASI_SAT__",
        ],
        [
          "modifier-prefixed x = 1\\nstatic [\"define\"] = { UNKNOWN }",
          `class Foo {\n  x = 1\n  static ["define"] = { __T3CODE_BUILD_UNKNOWN_ASI_MOD__: "1" };\n}`,
          "__T3CODE_BUILD_UNKNOWN_ASI_MOD__",
        ],
        [
          "nested runtime object { [\"define\"]: { UNKNOWN } } inside bracket-indexed initializer",
          `class Foo {\n  x = obj\n  ["foo"] = { ["define"]: { __T3CODE_BUILD_UNKNOWN_ASI_NESTED_OBJ__: "1" } };\n}`,
          "__T3CODE_BUILD_UNKNOWN_ASI_NESTED_OBJ__",
        ],
        [
          "`as () => void` followed by newline + `[\"define\"] = { UNKNOWN }`",
          `class C {\n  x = a as () => void\n  ["define"] = { __T3CODE_BUILD_UNKNOWN_ASI_AS_FN__: "1" };\n}`,
          "__T3CODE_BUILD_UNKNOWN_ASI_AS_FN__",
        ],
        [
          "`satisfies () => void` followed by newline + `[\"define\"] = { UNKNOWN }`",
          `class C {\n  x = a satisfies () => void\n  ["define"] = { __T3CODE_BUILD_UNKNOWN_ASI_SAT_FN__: "1" };\n}`,
          "__T3CODE_BUILD_UNKNOWN_ASI_SAT_FN__",
        ],
        [
          "`as (() => void)` parenthesized function type followed by newline + `[\"define\"] = { UNKNOWN }`",
          `class C {\n  x = a as (() => void)\n  ["define"] = { __T3CODE_BUILD_UNKNOWN_ASI_AS_PAREN_FN__: "1" };\n}`,
          "__T3CODE_BUILD_UNKNOWN_ASI_AS_PAREN_FN__",
        ],
        [
          "`as <T>(v: T) => T` generic function type followed by newline + `[\"define\"] = { UNKNOWN }`",
          `class C {\n  x = a as <T>(v: T) => T\n  ["define"] = { __T3CODE_BUILD_UNKNOWN_ASI_AS_GEN_FN__: "1" };\n}`,
          "__T3CODE_BUILD_UNKNOWN_ASI_AS_GEN_FN__",
        ],
        [
          "`as () => { [\"define\"]: string }` followed by newline + `[\"define\"] = { UNKNOWN }`",
          `class C {\n  x = a as () => { ["define"]: string }\n  ["define"] = { __T3CODE_BUILD_UNKNOWN_ASI_AS_FN_OBJ__: "1" };\n}`,
          "__T3CODE_BUILD_UNKNOWN_ASI_AS_FN_OBJ__",
        ],
        [
          "`as readonly { [\"define\"]: string }[]` followed by newline + `[\"define\"] = { UNKNOWN }`",
          `class C {\n  x = a as readonly { ["define"]: string }[]\n  ["define"] = { __T3CODE_BUILD_UNKNOWN_ASI_AS_RO_ARR__: "1" };\n}`,
          "__T3CODE_BUILD_UNKNOWN_ASI_AS_RO_ARR__",
        ],
        [
          "instantiation `x = f<number>` followed by newline + `define = { UNKNOWN }`",
          `class C {\n  x = f<number>\n  define = { __T3CODE_BUILD_UNKNOWN_ASI_INST_DEFINE__: "1" };\n}`,
          "__T3CODE_BUILD_UNKNOWN_ASI_INST_DEFINE__",
        ],
        [
          "instantiation `x = f<number>` followed by newline + `\"define\" = { UNKNOWN }`",
          `class C {\n  x = f<number>\n  "define" = { __T3CODE_BUILD_UNKNOWN_ASI_INST_STR_DEFINE__: "1" };\n}`,
          "__T3CODE_BUILD_UNKNOWN_ASI_INST_STR_DEFINE__",
        ],
        [
          "instantiation `x = f<number>` followed by newline + `static [\"define\"] = { UNKNOWN }`",
          `class C {\n  x = f<number>\n  static ["define"] = { __T3CODE_BUILD_UNKNOWN_ASI_INST_STATIC__: "1" };\n}`,
          "__T3CODE_BUILD_UNKNOWN_ASI_INST_STATIC__",
        ],
        [
          "nested instantiation `x = f<Array<number>>` followed by newline + `static [\"define\"] = { UNKNOWN }`",
          `class C {\n  x = f<Array<number>>\n  static ["define"] = { __T3CODE_BUILD_UNKNOWN_ASI_INST_NESTED__: "1" };\n}`,
          "__T3CODE_BUILD_UNKNOWN_ASI_INST_NESTED__",
        ],
        [
          "instantiation `x = f<number> as () => void` followed by newline + `[\"define\"] = { UNKNOWN }`",
          `class C {\n  x = f<number> as () => void\n  ["define"] = { __T3CODE_BUILD_UNKNOWN_ASI_INST_AS__: "1" };\n}`,
          "__T3CODE_BUILD_UNKNOWN_ASI_INST_AS__",
        ],
        [
          "instantiation `x = f<number>` with nested runtime `{ [\"define\"]: { UNKNOWN } }` inside bracket-indexed assignment",
          `class C {\n  x = f<number>\n  ["foo"] = { ["define"]: { __T3CODE_BUILD_UNKNOWN_ASI_INST_NESTED_OBJ__: "1" } };\n}`,
          "__T3CODE_BUILD_UNKNOWN_ASI_INST_NESTED_OBJ__",
        ],
        [
          "bare class field `type` followed by newline + `[\"define\"] = { UNKNOWN }`",
          `class C {\n  type\n  ["define"] = { __T3CODE_BUILD_UNKNOWN_ASI_BARE_TYPE_COMP__: "1" };\n}`,
          "__T3CODE_BUILD_UNKNOWN_ASI_BARE_TYPE_COMP__",
        ],
        [
          "bare class field `type` followed by newline + `define = { UNKNOWN }`",
          `class C {\n  type\n  define = { __T3CODE_BUILD_UNKNOWN_ASI_BARE_TYPE_DEF__: "1" };\n}`,
          "__T3CODE_BUILD_UNKNOWN_ASI_BARE_TYPE_DEF__",
        ],
        [
          "bare class field `type` followed by newline + `foo = { [\"define\"]: { UNKNOWN } }` (must not parse as TS type alias)",
          `class C {\n  type\n  foo = { ["define"]: { __T3CODE_BUILD_UNKNOWN_ASI_BARE_TYPE_FOO__: "1" } };\n}`,
          "__T3CODE_BUILD_UNKNOWN_ASI_BARE_TYPE_FOO__",
        ],
        [
          "bare class field `interface` followed by newline + `foo = { [\"define\"]: { UNKNOWN } }`",
          `class C {\n  interface\n  foo = { ["define"]: { __T3CODE_BUILD_UNKNOWN_ASI_BARE_IFACE_FOO__: "1" } };\n}`,
          "__T3CODE_BUILD_UNKNOWN_ASI_BARE_IFACE_FOO__",
        ],
        [
          "bare class field `interface` followed by newline + method returning `{ [\"define\"]: { UNKNOWN } }`",
          `class C {\n  interface\n  m() { return { ["define"]: { __T3CODE_BUILD_UNKNOWN_ASI_BARE_IFACE_METHOD__: "1" } }; }\n}`,
          "__T3CODE_BUILD_UNKNOWN_ASI_BARE_IFACE_METHOD__",
        ],
        [
          "top-level `type\\nfoo = { [\"define\"]: { UNKNOWN } }` (TS forbids newline after `type`)",
          `type\nfoo = { ["define"]: { __T3CODE_BUILD_UNKNOWN_TOP_TYPE_NL__: "1" } };`,
          "__T3CODE_BUILD_UNKNOWN_TOP_TYPE_NL__",
        ],
        [
          "unterminated `x = obj\\n[\"define\"] = { UNKNOWN }` parses as `obj[\"define\"] = ...` and IS audited (Review 11 #2; escape caught by Review 14 #1)",
          `class Foo {\n  x = obj\n  ["define"] = { __T3CODE_BUILD_UNKNOWN_ASI_INDEX_DEF__: "1" };\n}`,
          "__T3CODE_BUILD_UNKNOWN_ASI_INDEX_DEF__",
          true,
        ],
        [
          "instantiation `x = f<number>\\n[\"define\"] = { UNKNOWN }` parses as `f<number>[\"define\"] = ...` and IS audited (Review 11 #2)",
          `class Foo {\n  x = f<number>\n  ["define"] = { __T3CODE_BUILD_UNKNOWN_ASI_INST_INDEX_DEF__: "1" };\n}`,
          "__T3CODE_BUILD_UNKNOWN_ASI_INST_INDEX_DEF__",
          true,
        ],
      ];

      for (const [label, snippet, expectedKey, expectEscapeUnresolved = false] of negativeAsiControls) {
        fs.writeFileSync(
          path.join(dir, "apps/server/vite.config.ts"),
          `${snippet}\n${baseKnown}`,
        );
        const report = checkViteConfigDefineDrift(dir, { target: "server" });
        assert.equal(report.ok, false, `Expected failure for ${label}`);
        if (expectEscapeUnresolved) {
          assert.ok(
            report.server.unresolved.some((u) => /escapes into unmodeled context/.test(u)),
            `Expected Review 14 #1 escape unresolved for ${label}, got: ${JSON.stringify(report.server.unresolved)}`,
          );
        } else {
          assert.deepEqual(report.server.unresolved, [], `Unexpected unresolved for ${label}`);
        }
        assert.deepEqual(report.server.unknownKeys, [expectedKey], `Unexpected keys for ${label}`);
      }
    });
  });

  it("treats U+2028 and U+2029 as ECMAScript/TS LineTerminators in whitespace, // comments, hashbangs, and class-field ASI", () => {
    // 1. Direct scanner checks: U+2028/U+2029 are skipped as whitespace (never emitted as punct)
    //    and terminate `//` comments & `#!` hashbangs.
    for (const [name, sep] of [
      ["U+2028", "\u2028"],
      ["U+2029", "\u2029"],
    ]) {
      const wsToks = tokenizeJs(`const a = 1${sep}const b = 2;`);
      assert.ok(
        !wsToks.some((t) => t.value === sep),
        `${name} must never be emitted as a token`,
      );
      assert.deepEqual(
        wsToks.map((t) => t.value),
        ["const", "a", "=", "1", "const", "b", "=", "2", ";"],
        `whitespace tokenization with ${name}`,
      );

      const commentToks = tokenizeJs(`// line comment${sep}const x = 1;`);
      assert.deepEqual(
        commentToks.map((t) => t.value),
        ["const", "x", "=", "1", ";"],
        `// comment termination on ${name}`,
      );

      const hashbangToks = tokenizeJs(`#!/usr/bin/env node${sep}const x = 1;`);
      assert.deepEqual(
        hashbangToks.map((t) => t.value),
        ["const", "x", "=", "1", ";"],
        `hashbang termination on ${name}`,
      );

      const stripped = stripJsComments(`// comment${sep}const x = 1;`);
      assert.ok(stripped.includes("const x = 1;"), `stripJsComments preserves code after ${name}`);
      assert.ok(stripped.includes(sep), `stripJsComments preserves ${name} line structure`);

      assert.deepEqual(
        extractRelativeChunkImports(`// comment${sep}import "./chunk-a.mjs";`),
        ["./chunk-a.mjs"],
        `extractRelativeChunkImports after // comment + ${name}`,
      );
      assert.deepEqual(
        extractRelativeChunkImports(`#!/usr/bin/env node${sep}import "./chunk-b.mjs";`),
        ["./chunk-b.mjs"],
        `extractRelativeChunkImports after hashbang + ${name}`,
      );
    }

    // 2. Vite config drift checks with U+2028 and U+2029 line terminators
    withTempDir((dir) => {
      fs.mkdirSync(path.join(dir, "apps/server"), { recursive: true });
      const knownServerDefines = buildKnownServerDefinesExport();

      // Positive: ES2019 string literals containing U+2028/U+2029 + class-field ASI type-only members
      for (const [label, snippet] of [
        [
          "ES2019 string literal containing U+2028 stays inside string",
          `const s = "a\u2028{ [\\"define\\"]: { __T3CODE_BUILD_UNKNOWN_STR_LS__: \\"1\\" } }";`,
        ],
        [
          "ES2019 string literal containing U+2029 stays inside string",
          `const s = "a\u2029{ [\\"define\\"]: { __T3CODE_BUILD_UNKNOWN_STR_PS__: \\"1\\" } }";`,
        ],
        [
          "U+2028 ASI after `as () => void` before typed class field",
          `class C { x = a as () => void\u2028y: { ["define"]: Record<string, string> }; }`,
        ],
        [
          "U+2029 ASI after `f<number>` before typed class field",
          `class C { x = f<number>\u2029y: { ["define"]: Record<string, string> }; }`,
        ],
      ]) {
        fs.writeFileSync(
          path.join(dir, "apps/server/vite.config.ts"),
          `${snippet}\n${knownServerDefines}`,
        );
        const report = checkViteConfigDefineDrift(dir, { target: "server" });
        assert.equal(report.ok, true, `${label}: ${report.errors.join("; ")}`);
        assert.deepEqual(report.server.unknownKeys, [], label);
        assert.deepEqual(report.server.unresolved, [], label);
      }

      const baseKnown = `
        export default {
          pack: {
            define: {
              __T3CODE_BUILD_CHANNEL__: JSON.stringify("nightly"),
            },
          },
        };
      `;

      // Negative controls: U+2028/U+2029 ASI boundaries, // comments, and hashbangs must expose runtime defines
      const negativeLineTermControls = [
        [
          "U+2028 ASI class field x: string -> [\"define\"] = { UNKNOWN }",
          `class C { x: string\u2028["define"] = { __T3CODE_BUILD_UNKNOWN_LS_ASI__: "1" }; }`,
          "__T3CODE_BUILD_UNKNOWN_LS_ASI__",
        ],
        [
          "U+2029 ASI class field x: string -> [\"define\"] = { UNKNOWN }",
          `class C { x: string\u2029["define"] = { __T3CODE_BUILD_UNKNOWN_PS_ASI__: "1" }; }`,
          "__T3CODE_BUILD_UNKNOWN_PS_ASI__",
        ],
        [
          "U+2028 ASI after `as () => void` -> [\"define\"] = { UNKNOWN }",
          `class C { x = a as () => void\u2028["define"] = { __T3CODE_BUILD_UNKNOWN_LS_AS_FN__: "1" }; }`,
          "__T3CODE_BUILD_UNKNOWN_LS_AS_FN__",
        ],
        [
          "U+2029 ASI after `f<number>` -> static [\"define\"] = { UNKNOWN }",
          `class C { x = f<number>\u2029static ["define"] = { __T3CODE_BUILD_UNKNOWN_PS_INST__: "1" }; }`,
          "__T3CODE_BUILD_UNKNOWN_PS_INST__",
        ],
        [
          "U+2028 terminates // comment before runtime define object",
          `// comment\u2028const bad = { ["define"]: { __T3CODE_BUILD_UNKNOWN_LS_COMMENT__: "1" } };`,
          "__T3CODE_BUILD_UNKNOWN_LS_COMMENT__",
        ],
        [
          "U+2029 terminates // comment before runtime define object",
          `// comment\u2029const bad = { ["define"]: { __T3CODE_BUILD_UNKNOWN_PS_COMMENT__: "1" } };`,
          "__T3CODE_BUILD_UNKNOWN_PS_COMMENT__",
        ],
        [
          "U+2028 terminates hashbang before runtime define object",
          `#!/usr/bin/env node\u2028const bad = { ["define"]: { __T3CODE_BUILD_UNKNOWN_LS_SHEBANG__: "1" } };`,
          "__T3CODE_BUILD_UNKNOWN_LS_SHEBANG__",
        ],
        [
          "U+2029 terminates hashbang before runtime define object",
          `#!/usr/bin/env node\u2029const bad = { ["define"]: { __T3CODE_BUILD_UNKNOWN_PS_SHEBANG__: "1" } };`,
          "__T3CODE_BUILD_UNKNOWN_PS_SHEBANG__",
        ],
      ];

      for (const [label, snippet, expectedKey] of negativeLineTermControls) {
        fs.writeFileSync(
          path.join(dir, "apps/server/vite.config.ts"),
          `${snippet}\n${baseKnown}`,
        );
        const report = checkViteConfigDefineDrift(dir, { target: "server" });
        assert.equal(report.ok, false, `Expected failure for ${label}`);
        assert.deepEqual(report.server.unresolved, [], `Unexpected unresolved for ${label}`);
        assert.deepEqual(report.server.unknownKeys, [expectedKey], `Unexpected keys for ${label}`);
      }
    });
  });

  it("handles contextual keywords in class-field ASI boundaries and expr as/satisfies <Type> per TS 6.0.3 grammar (Review 9 #1)", () => {
    withTempDir((dir) => {
      fs.mkdirSync(path.join(dir, "apps/server"), { recursive: true });
      const knownServerDefines = buildKnownServerDefinesExport();

      const contextualAsKeywords = [
        "async",
        "of",
        "as",
        "satisfies",
        "readonly",
        "keyof",
        "infer",
        "unique",
        "type",
        "interface",
        "namespace",
        "let",
        "static",
        "public",
        "private",
        "protected",
        "implements",
        "package",
      ];
      const positiveFixtures = [
        ...contextualAsKeywords.map((kw) => [
          `${kw} as/satisfies { ["define"]: string }`,
          `const a_${kw} = ${kw} as { ["define"]: string };\nconst b_${kw} = ${kw} satisfies { ["define"]: string };`,
        ]),
        [
          "class expression named `as`/`satisfies` and class {} as/satisfies",
          `const c1 = class as { ["define"]: string };\nconst c2 = class satisfies { ["define"]: string };\nconst c3 = class {} as { ["define"]: string };`,
        ],
        [
          "property access obj.await / obj.yield / obj.class as { ['define']: string }",
          `const p1 = obj.await as { ["define"]: string };\nconst p2 = obj?.yield satisfies { ["define"]: string };\nconst p3 = obj.class as { ["define"]: string };`,
        ],
        [
          "class field contextual keywords followed by newline + ['other'] = ... bracket indexing",
          [
            "async",
            "of",
            "as",
            "satisfies",
            "readonly",
            "keyof",
            "infer",
            "unique",
            "await",
            "yield",
            "let",
          ]
            .map(
              (kw, idx) =>
                `class CIdx_${idx} {\n  x = ${kw}\n  ["other"] = { __T3CODE_BUILD_VERSION__: "1" }\n  y: { ["define"]: Record<string, string> };\n}`,
            )
            .join("\n"),
        ],
        [
          "class field `x = a as\\n{ ['define']: string }` followed by typed field",
          `class CAsNl {\n  x = a as\n  { ["define"]: string }\n  y: { ["define"]: string };\n}`,
        ],
        [
          "class field reserved prefix `new`/`typeof`/`in`/`instanceof` across newline before typed field",
          `class CResNl {\n  x = new\n  Foo()\n  y = typeof\n  z\n  w = a instanceof\n  Bar\n  tail: { ["define"]: string };\n}`,
        ],
        [
          "ASI before top-level `type` alias",
          `const pre = 1\ntype Foo = { ["define"]: string }`,
        ],
      ];

      for (const [label, snippet] of positiveFixtures) {
        fs.writeFileSync(
          path.join(dir, "apps/server/vite.config.ts"),
          `${snippet}\n${knownServerDefines}`,
        );
        const report = checkViteConfigDefineDrift(dir, { target: "server" });
        assert.equal(report.ok, true, `${label}: ${report.errors.join("; ")}`);
        assert.deepEqual(report.server.unknownKeys, [], label);
        assert.deepEqual(report.server.unresolved, [], label);
      }

      const baseKnown = `
        export default {
          pack: {
            define: {
              __T3CODE_BUILD_CHANNEL__: JSON.stringify("nightly"),
            },
          },
        };
      `;

      const asiKeywords = [
        "async",
        "of",
        "as",
        "satisfies",
        "readonly",
        "keyof",
        "infer",
        "unique",
        "await",
        "yield",
        "let",
        "type",
        "interface",
        "namespace",
      ];
      const negativeControls = [];
      const lineTerms = [
        ["LF", "\n"],
        ["CRLF", "\r\n"],
        ["LS", "\u2028"],
        ["PS", "\u2029"],
      ];
      for (const kw of asiKeywords) {
        for (const [ltName, lt] of lineTerms) {
          const key = `__T3CODE_BUILD_UNKNOWN_KW_${kw.toUpperCase()}_${ltName}__`;
          negativeControls.push([
            `class field x = ${kw} + ${ltName} + define = { UNKNOWN }`,
            `class C {${lt}  x = ${kw}${lt}  define = { ${key}: "1" }${lt}  tail: { ["define"]: string };${lt}}`,
            key,
          ]);
        }
      }
      negativeControls.push(
        [
          "class field `x = a as\\nT\\ndefine = { UNKNOWN }`",
          `class C {\n  x = a as\n  T\n  define = { __T3CODE_BUILD_UNKNOWN_AS_NL_DEF__: "1" }\n}`,
          "__T3CODE_BUILD_UNKNOWN_AS_NL_DEF__",
        ],
        [
          "class field `x = a satisfies\\nT\\n['define'] = { UNKNOWN }`",
          `class C {\n  x = a satisfies\n  T\n  ["define"] = { __T3CODE_BUILD_UNKNOWN_SAT_NL_DEF__: "1" }\n}`,
          "__T3CODE_BUILD_UNKNOWN_SAT_NL_DEF__",
        ],
        [
          "class field `x = async\\nstatic ['define'] = { UNKNOWN }`",
          `class C {\n  x = async\n  static ["define"] = { __T3CODE_BUILD_UNKNOWN_ASYNC_STATIC_DEF__: "1" }\n}`,
          "__T3CODE_BUILD_UNKNOWN_ASYNC_STATIC_DEF__",
        ],
        [
          "class field `x = obj.return\\ndefine = { UNKNOWN }`",
          `class C {\n  x = obj.return\n  define = { __T3CODE_BUILD_UNKNOWN_PROP_RET_DEF__: "1" }\n}`,
          "__T3CODE_BUILD_UNKNOWN_PROP_RET_DEF__",
        ],
        [
          "`class as { m() { return { ['define']: { UNKNOWN } }; } }`",
          `const z = class as { m() { return { ["define"]: { __T3CODE_BUILD_UNKNOWN_CLASS_AS_M__: "1" } }; } };`,
          "__T3CODE_BUILD_UNKNOWN_CLASS_AS_M__",
        ],
        [
          "class field `x = async\\n['define'] = { UNKNOWN }` bracket indexing IS audited (Review 11 #2; escape caught by Review 14 #1)",
          `class CIdxNeg {\n  x = async\n  ["define"] = { __T3CODE_BUILD_UNKNOWN_ASYNC_IDX_DEF__: "1" };\n}`,
          "__T3CODE_BUILD_UNKNOWN_ASYNC_IDX_DEF__",
          true,
        ],
      );

      for (const [label, snippet, expectedKey, expectEscapeUnresolved = false] of negativeControls) {
        fs.writeFileSync(
          path.join(dir, "apps/server/vite.config.ts"),
          `${snippet}\n${baseKnown}`,
        );
        const report = checkViteConfigDefineDrift(dir, { target: "server" });
        assert.equal(report.ok, false, `Expected failure for ${label}`);
        if (expectEscapeUnresolved) {
          assert.ok(
            report.server.unresolved.some((u) => /escapes into unmodeled context/.test(u)),
            `Expected Review 14 #1 escape unresolved for ${label}, got: ${JSON.stringify(report.server.unresolved)}`,
          );
        } else {
          assert.deepEqual(report.server.unresolved, [], `Unexpected unresolved for ${label}`);
        }
        assert.deepEqual(report.server.unknownKeys, [expectedKey], `Unexpected keys for ${label}`);
      }
    });
  });

  it("handles arrow return types containing function/constructor/conditional/predicate types while rejecting parenthesized non-function types (Review 9 #4b)", () => {
    withTempDir((dir) => {
      fs.mkdirSync(path.join(dir, "apps/server"), { recursive: true });
      const knownServerDefines = buildKnownServerDefinesExport();

      const positiveArrowRetFixtures = [
        [
          "unparenthesized function return type",
          `const f = (): () => { ["define"]: string } => () => ({ ["define"]: {} });`,
        ],
        [
          "curried unparenthesized function return types",
          `const f = (): (a: number) => (b: { ["define"]: string }) => { ["define"]: number } => () => () => ({ ["define"]: {} });`,
        ],
        [
          "generic unparenthesized function return type",
          `const f = (): <U extends { ["define"]: string }>(u: U) => { ["define"]: U } => () => ({ ["define"]: {} as any });`,
        ],
        [
          "constructor and abstract generic constructor return types",
          `const f1 = (): new (a: { ["define"]: string }) => { ["define"]: string } => null as any;\nconst f2 = (): abstract new <U>(u: U) => { ["define"]: U } => null as any;\nconst f3 = (): abstract new () => <U>(u: U) => (v: number) => { ["define"]: U } => null as any;`,
        ],
        [
          "conditional and nested conditional return types with function/constructor branches",
          `const c1 = <T>(): T extends () => { ["define"]: string } ? new () => { ["define"]: number } : abstract new () => { ["define"]: boolean } => null as any;\nconst c2 = <T>(): T extends string ? T extends "a" ? () => { ["define"]: string } : () => { ["define"]: number } : () => boolean => null as any;`,
        ],
        [
          "type predicate and asserts predicate return types with function/constructor types",
          `const p1 = (x: unknown): x is () => { ["define"]: string } => false;\nconst p2 = (x: unknown): asserts x is () => { ["define"]: string } => {};\nconst p3 = (x: unknown): x is new () => { ["define"]: string } => false;\nconst p4 = (x: unknown): x is <U>(u: U) => { ["define"]: U } => false;`,
        ],
        [
          "binding pattern, rest, this, and higher-order function params in return FunctionType",
          `const b1 = (): ({ a, b: [c] }: { a: string; b: [number] }) => { ["define"]: string } => null as any;\nconst b2 = (): ([x, , ...rest]: number[]) => { ["define"]: string } => null as any;\nconst b3 = (): (this: void, a: { ["define"]: string }) => { ["define"]: string } => null as any;\nconst b4 = (): (cb: (x: { ["define"]: string }) => { ["define"]: number }) => { ["define"]: boolean } => null as any;`,
        ],
        [
          "parenthesized function/constructor types and async generic arrow",
          `const g1 = (): (() => { ["define"]: string }) | null => null;\nconst g2 = async <T extends { ["define"]: string }>(a: T): Promise<() => { ["define"]: T }> => async () => ({ ["define"]: {} as any });`,
        ],
      ];

      for (const [label, snippet] of positiveArrowRetFixtures) {
        fs.writeFileSync(
          path.join(dir, "apps/server/vite.config.ts"),
          `${snippet}\n${knownServerDefines}`,
        );
        const report = checkViteConfigDefineDrift(dir, { target: "server" });
        assert.equal(report.ok, true, `${label}: ${report.errors.join("; ")}`);
        assert.deepEqual(report.server.unknownKeys, [], label);
        assert.deepEqual(report.server.unresolved, [], label);
      }

      const baseKnown = `
        export default {
          pack: {
            define: {
              __T3CODE_BUILD_CHANNEL__: JSON.stringify("nightly"),
            },
          },
        };
      `;

      const negativeArrowRetControls = [
        [
          "runtime define in body of arrow returning `() => { ['define']: string }`",
          `const f = (): () => { ["define"]: string } => () => ({ ["define"]: { __T3CODE_BUILD_UNKNOWN_RET_FN__: "1" } });`,
          "__T3CODE_BUILD_UNKNOWN_RET_FN__",
        ],
        [
          "runtime define in block body of arrow returning `new () => { ['define']: string }`",
          `const f = (): new () => { ["define"]: string } => { return { ["define"]: { __T3CODE_BUILD_UNKNOWN_RET_NEW__: "1" } } as any; };`,
          "__T3CODE_BUILD_UNKNOWN_RET_NEW__",
        ],
        [
          "runtime define in body of arrow returning `abstract new <T>() => { ['define']: T }`",
          `const f = (): abstract new <T>() => { ["define"]: T } => { return { ["define"]: { __T3CODE_BUILD_UNKNOWN_RET_ABS__: "1" } } as any; };`,
          "__T3CODE_BUILD_UNKNOWN_RET_ABS__",
        ],
        [
          "runtime define in body of arrow returning `<U>(u: U) => { ['define']: U }`",
          `const f = (): <U>(u: U) => { ["define"]: U } => (u) => ({ ["define"]: { __T3CODE_BUILD_UNKNOWN_RET_GEN__: "1" } } as any);`,
          "__T3CODE_BUILD_UNKNOWN_RET_GEN__",
        ],
        [
          "runtime define in body of arrow returning conditional function type",
          `const f = <T>(): T extends () => { ["define"]: string } ? () => { ["define"]: number } : new () => { ["define"]: boolean } => () => ({ ["define"]: { __T3CODE_BUILD_UNKNOWN_RET_COND__: "1" } });`,
          "__T3CODE_BUILD_UNKNOWN_RET_COND__",
        ],
        [
          "runtime define in body of arrow returning predicate `x is () => { ['define']: string }`",
          `const f = (x: unknown): x is () => { ["define"]: string } => ({ ["define"]: { __T3CODE_BUILD_UNKNOWN_RET_PRED__: "1" } } as any);`,
          "__T3CODE_BUILD_UNKNOWN_RET_PRED__",
        ],
        [
          "parenthesized non-function `(void) => ({ define: ... })`",
          `const f = (): (void) => ({ ["define"]: { __T3CODE_BUILD_UNKNOWN_PAR_VOID__: "1" } });`,
          "__T3CODE_BUILD_UNKNOWN_PAR_VOID__",
        ],
        [
          "parenthesized non-function `({ ['define']: string; }) => ({ define: ... })`",
          `const f = (): ({ ["define"]: string; }) => ({ ["define"]: { __T3CODE_BUILD_UNKNOWN_PAR_SEMI__: "1" } });`,
          "__T3CODE_BUILD_UNKNOWN_PAR_SEMI__",
        ],
        [
          "parenthesized non-function `({ a?: string }) => ({ define: ... })`",
          `const f = (): ({ a?: string }) => ({ ["define"]: { __T3CODE_BUILD_UNKNOWN_PAR_OPT__: "1" } });`,
          "__T3CODE_BUILD_UNKNOWN_PAR_OPT__",
        ],
        [
          "parenthesized non-function `({ readonly ['define']: string }) => ({ define: ... })`",
          `const f = (): ({ readonly ["define"]: string }) => ({ ["define"]: { __T3CODE_BUILD_UNKNOWN_PAR_RO__: "1" } });`,
          "__T3CODE_BUILD_UNKNOWN_PAR_RO__",
        ],
        [
          "parenthesized non-function `({ a(): { ['define']: string } }) => ({ define: ... })`",
          `const f = (): ({ a(): { ["define"]: string } }) => ({ ["define"]: { __T3CODE_BUILD_UNKNOWN_PAR_METH__: "1" } });`,
          "__T3CODE_BUILD_UNKNOWN_PAR_METH__",
        ],
        [
          "parenthesized non-function `({ [k: string]: { ['define']: string } }) => ({ define: ... })`",
          `const f = (): ({ [k: string]: { ["define"]: string } }) => ({ ["define"]: { __T3CODE_BUILD_UNKNOWN_PAR_IDX__: "1" } });`,
          "__T3CODE_BUILD_UNKNOWN_PAR_IDX__",
        ],
        [
          "parenthesized non-function `({ [K in keyof T]: { ['define']: string } }) => ({ define: ... })`",
          `const f = <T>(): ({ [K in keyof T]: { ["define"]: string } }) => ({ ["define"]: { __T3CODE_BUILD_UNKNOWN_PAR_MAP__: "1" } });`,
          "__T3CODE_BUILD_UNKNOWN_PAR_MAP__",
        ],
        [
          "parenthesized non-function `([a: string]) => ({ define: ... })`",
          `const f = (): ([a: string]) => ({ ["define"]: { __T3CODE_BUILD_UNKNOWN_PAR_NTUP__: "1" } });`,
          "__T3CODE_BUILD_UNKNOWN_PAR_NTUP__",
        ],
        [
          "parenthesized non-function `([{ ['define']: string }?]) => ({ define: ... })`",
          `const f = (): ([{ ["define"]: string }?]) => ({ ["define"]: { __T3CODE_BUILD_UNKNOWN_PAR_OTUP__: "1" } });`,
          "__T3CODE_BUILD_UNKNOWN_PAR_OTUP__",
        ],
        [
          "parenthesized non-function `([...{ ['define']: string }[]]) => ({ define: ... })`",
          `const f = (): ([...{ ["define"]: string }[]]) => ({ ["define"]: { __T3CODE_BUILD_UNKNOWN_PAR_RTUP__: "1" } });`,
          "__T3CODE_BUILD_UNKNOWN_PAR_RTUP__",
        ],
        [
          "parenthesized non-function `(string[]) => ({ define: ... })`",
          `const f = (): (string[]) => ({ ["define"]: { __T3CODE_BUILD_UNKNOWN_PAR_ARR__: "1" } });`,
          "__T3CODE_BUILD_UNKNOWN_PAR_ARR__",
        ],
        [
          "parenthesized non-function `(Foo | Bar) => ({ define: ... })`",
          `const f = (): (Foo | Bar) => ({ ["define"]: { __T3CODE_BUILD_UNKNOWN_PAR_UNION__: "1" } });`,
          "__T3CODE_BUILD_UNKNOWN_PAR_UNION__",
        ],
        [
          "parenthesized non-function `({ ['define']: string } & { other: number }) => ({ define: ... })`",
          `const f = (): ({ ["define"]: string } & { other: number }) => ({ ["define"]: { __T3CODE_BUILD_UNKNOWN_PAR_INTER__: "1" } });`,
          "__T3CODE_BUILD_UNKNOWN_PAR_INTER__",
        ],
        [
          "parenthesized non-function `(readonly string[]) => ({ define: ... })`",
          `const f = (): (readonly string[]) => ({ ["define"]: { __T3CODE_BUILD_UNKNOWN_PAR_ROARR__: "1" } });`,
          "__T3CODE_BUILD_UNKNOWN_PAR_ROARR__",
        ],
        [
          "param named `is` with return type `is` `(is: unknown): is => ({ define: ... })`",
          `const f = (is: unknown): is => ({ ["define"]: { __T3CODE_BUILD_UNKNOWN_IS_PARAM__: "1" } });`,
          "__T3CODE_BUILD_UNKNOWN_IS_PARAM__",
        ],
        [
          "ternary curried branch `cond ? (a) : (b) => (c) => ({ define: ... })`",
          `const f = cond ? (a) : (b) => (c) => ({ ["define"]: { __T3CODE_BUILD_UNKNOWN_TERN_CURRY__: "1" } });`,
          "__T3CODE_BUILD_UNKNOWN_TERN_CURRY__",
        ],
      ];

      for (const [label, snippet, expectedKey] of negativeArrowRetControls) {
        fs.writeFileSync(
          path.join(dir, "apps/server/vite.config.ts"),
          `${snippet}\n${baseKnown}`,
        );
        const report = checkViteConfigDefineDrift(dir, { target: "server" });
        assert.equal(report.ok, false, `Expected failure for ${label}`);
        assert.deepEqual(report.server.unresolved, [], `Unexpected unresolved for ${label}`);
        assert.deepEqual(report.server.unknownKeys, [expectedKey], `Unexpected keys for ${label}`);
      }
    });
  });

  it("fails closed on zero server define keys and surfaces dropped known-key warnings loudly in build scripts", async () => {
    await withTempDirAsync(async (dir) => {
      fs.mkdirSync(path.join(dir, "apps/server"), { recursive: true });
      fs.mkdirSync(path.join(dir, "apps/desktop"), { recursive: true });
      fs.mkdirSync(path.join(dir, "node_modules/.bin"), { recursive: true });
      fs.mkdirSync(path.join(dir, "node_modules/vite-plus/dist"), { recursive: true });
      fs.writeFileSync(path.join(dir, "node_modules/.bin/vp"), "#!/bin/sh\n");
      fs.writeFileSync(path.join(dir, "node_modules/vite-plus/dist/pack.js"), "export {};\n");

      // Zero server define keys -> fails closed
      fs.writeFileSync(
        path.join(dir, "apps/server/vite.config.ts"),
        `export default { pack: { define: { OTHER_KEY: "1" } } };`,
      );
      const zeroReport = checkViteConfigDefineDrift(dir, { target: "server" });
      assert.equal(zeroReport.ok, false);
      assert.ok(zeroReport.errors.some((e) => e.includes("No __T3CODE_*__ define keys found")));

      // Dropped known keys in server & desktop -> build-server.mjs --check & build-desktop-main.mjs --check warn loudly on stderr
      fs.writeFileSync(
        path.join(dir, "apps/server/vite.config.ts"),
        `export default { pack: { define: { __T3CODE_BUILD_CHANNEL__: "nightly" } } };`,
      );
      fs.writeFileSync(
        path.join(dir, "apps/desktop/vite.config.ts"),
        `const publicConfigDefine = { __T3CODE_BUILD_CLERK_PUBLISHABLE_KEY__: "" };
         export default { pack: [{ entry: ["src/main.ts"], define: publicConfigDefine }] };`,
      );

      const asarPath = path.join(dir, "synth.asar");
      await createSyntheticAsar(asarPath, {
        packageJson: {
          name: "t3code",
          version: "0.1.17-nightly.20261217.6347",
          buildVersion: "0.1.17-nightly.20261217.6347",
          t3codeCommitHash: "24076bc88d63",
        },
        serverFiles: {
          "bin.mjs": `import "./hasCloudPublicConfig-Be6ZCwIJ.mjs";`,
          "claude-history-worker.mjs": `export const ok = 1;`,
          "hasCloudPublicConfig-Be6ZCwIJ.mjs": `function readBuildTimeValue(e){return e===void 0?"":e.trim()}const e=normalizeSecureRelayUrl("${FAKE_RELAY_URL}")??"",t=readBuildTimeValue("${FAKE_CLERK_KEY}"),n=readBuildTimeValue("${FAKE_CLERK_CLIENT_ID}"),r=!!((normalizeSecureRelayUrl(process.env.T3CODE_RELAY_URL??"")??e)&&(process.env.T3CODE_CLERK_PUBLISHABLE_KEY?.trim()||t)&&(process.env.T3CODE_CLERK_CLI_OAUTH_CLIENT_ID?.trim()||n));function resolveLoopbackAuthorizationStage(){return"nightly"}const releaseResourceAttributes=(x)=>({"t3code.release.channel":x}),Z="nightly";const rr={...releaseResourceAttributes(Z,x)};const go={tracesUrl:readBuildTimeValue("${FAKE_OTLP_URL}"),tracesDataset:readBuildTimeValue("${FAKE_OTLP_DATASET}"),tracesToken:readBuildTimeValue("${FAKE_OTLP_TOKEN}")};function resolveRelayClientTracingConfig(a=process.env,b=go){return a.T3CODE_RELAY_CLIENT_OTLP_TRACES_URL||b.tracesUrl}`,
        },
        desktopPreload: `const dyn = buildConnect(); electron.contextBridge.exposeInMainWorld("desktopBridge", { connectConfig: dyn });`,
      });

      const srvChk = runNode(BUILD_SERVER_SCRIPT, ["--check", asarPath, dir]);
      assert.equal(srvChk.status, 0, srvChk.stderr || srvChk.stdout);
      assert.match(srvChk.stderr, /\[build-server\] WARNING: Known define key\(s\) no longer present/);
      assert.equal(JSON.parse(srvChk.stdout).ok, true);

      const deskChk = runNode(BUILD_DESKTOP_SCRIPT, ["--check", asarPath, dir]);
      assert.equal(deskChk.status, 0, deskChk.stderr || deskChk.stdout);
      assert.match(deskChk.stderr, /\[build-desktop-main\] WARNING: Known define key\(s\) no longer present/);
      assert.match(deskChk.stderr, /non-null connectConfig that could not be extracted/);
      assert.equal(JSON.parse(deskChk.stdout).ok, true);
    });
  });

  it("handles all Opus Review 10 TypeScript grammar triggers (#5-#13) with zero false positives or missed defines", () => {
    withTempDir((dir) => {
      fs.mkdirSync(path.join(dir, "apps/server"), { recursive: true });
      const knownServerDefines = buildKnownServerDefinesExport();

      const positiveTriggerFixtures = [
        [
          "#5 ASI without semicolons around type/interface aliases",
          `type A5 = { ["define"]: string }\nconst z5 = { ok: 1 }\ninterface B5 { ["define"]: string }\nconst y5 = 2`,
        ],
        [
          "#6 division after type cast",
          `const d6a = a as Promise<{ ["define"]: string }> / 2;\nconst d6b = (b as { ["define"]: number }) / 2 / 3;`,
        ],
        [
          "#7 of/type/await class fields, generic methods, and of<T>(a)/type<T>(a) calls",
          `
          class C7 {
            of = f<{ ["define"]: string }>
            type = g<{ ["define"]: string }>
            await = h<{ ["define"]: string }>
            of<T = { ["define"]: string }>(x: T): { ["define"]: string } { return {} as any; }
            type<T = { ["define"]: string }>(x: T): { ["define"]: string } { return {} as any; }
            await<T = { ["define"]: string }>(x: T): { ["define"]: string } { return {} as any; }
          }
          const c7a = of<{ ["define"]: string }>(a);
          const c7b = type<{ ["define"]: string }>(a);
          `,
        ],
        [
          "#8 !as / !satisfies class fields",
          `
          class C8 {
            x = y! as { ["define"]: string }
            y = z! satisfies { ["define"]: string }
            z!: { ["define"]: string } = {} as any
            tail: { ["define"]: string }
          }
          `,
        ],
        [
          "#9 a as is / a as abstract and bare instanceof class member",
          `
          class C9Is {
            x = a as is
            tail: { ["define"]: string }
          }
          class C9Abs {
            y = b as abstract
            tail: { ["define"]: string }
          }
          class C9Instof {
            instanceof: { ["define"]: string }
            tail: { ["define"]: string }
          }
          class C9Bare {
            instanceof
            tail: { ["define"]: string }
          }
          `,
        ],
        [
          "#10 nested generic casts and Promise<<U>() => T>",
          `
          const g10a = < <U>(a: U) => { ["define"]: string }>fn;
          const g10b = <(<U>(a: U) => { ["define"]: string })>fn;
          const g10c: Promise<<U>() => { ["define"]: string }> = null as any;
          const g10d = foo<<U>() => { ["define"]: string }>(1);
          `,
        ],
        [
          "#11 ${x as T} / ${x satisfies T}, arrow params in templates, and after ??=/||=/+=",
          `
          const t11 = \`\${x as { ["define"]: string }}|\${y satisfies { ["define"]: string }}|\${(p: { ["define"]: string }) => p}\`;
          let a11: any, b11: any, c11: any;
          a11 ??= (p: { ["define"]: string }) => p;
          b11 ||= (p: { ["define"]: string }) => p;
          c11 += (p: { ["define"]: string }) => p;
          `,
        ],
        [
          "#12 generic defaults inside parens and brackets",
          `
          const f12a = f<(<U = { ["define"]: string }>(u: U) => { ["define"]: U }) | null>(a);
          const f12b = f<[<U = { ["define"]: string }>(u: U) => { ["define"]: string }]>(a);
          `,
        ],
        [
          "#13 ASI foo(x)\\ntype Z = ... and a as {define...} < 3",
          `
          foo(x)
          type Z13 = { ["define"]: string }
          const cmp13 = a as { ["define"]: number } < 3;
          `,
        ],
      ];

      for (const [label, snippet] of positiveTriggerFixtures) {
        fs.writeFileSync(
          path.join(dir, "apps/server/vite.config.ts"),
          `${snippet}\n${knownServerDefines}`,
        );
        const report = checkViteConfigDefineDrift(dir, { target: "server" });
        assert.equal(report.ok, true, `${label}: ${report.errors.join("; ")}`);
        assert.deepEqual(report.server.unknownKeys, [], label);
        assert.deepEqual(report.server.unresolved, [], label);
      }

      const baseKnown = `
        export default {
          pack: {
            define: {
              __T3CODE_BUILD_CHANNEL__: JSON.stringify("nightly"),
            },
          },
        };
      `;

      const negativeTriggerControls = [
        [
          "#5 ASI type A \\n const z = { define: ... }",
          `type A5 = { ["define"]: string }\nconst z5 = { ["define"]: { __T3CODE_BUILD_5_ASI__: "1" } }`,
          "__T3CODE_BUILD_5_ASI__",
        ],
        [
          "#6 division after cast followed by runtime define",
          `const d6 = a as Promise<{ ["define"]: string }> / 2 + ({ ["define"]: { __T3CODE_BUILD_6_DIV__: "1" } } as any);`,
          "__T3CODE_BUILD_6_DIV__",
        ],
        [
          "#7 of<T> class field followed by semicolon + define field",
          `class C7N { of = f<{ ["define"]: string }>; ["define"] = { __T3CODE_BUILD_7_FIELD__: "1" }; }`,
          "__T3CODE_BUILD_7_FIELD__",
        ],
        [
          "#7 of<T>({ define: ... }) call argument",
          `const c7n = of<{ ["define"]: string }>({ ["define"]: { __T3CODE_BUILD_7_OF_CALL__: "1" } });`,
          "__T3CODE_BUILD_7_OF_CALL__",
        ],
        [
          "#7 type<T>({ define: ... }) call argument",
          `const c7tn = type<{ ["define"]: string }>({ ["define"]: { __T3CODE_BUILD_7_TYPE_CALL__: "1" } });`,
          "__T3CODE_BUILD_7_TYPE_CALL__",
        ],
        [
          "#8 !as class field followed by ['define'] = ...",
          `class C8N1 { x = y! as { ["define"]: string }\n["define"] = { __T3CODE_BUILD_8_AS__: "1" } }`,
          "__T3CODE_BUILD_8_AS__",
        ],
        [
          "#8 !satisfies class field followed by ['define'] = ...",
          `class C8N2 { x = y! satisfies { ["define"]: string }\n["define"] = { __T3CODE_BUILD_8_SAT__: "1" } }`,
          "__T3CODE_BUILD_8_SAT__",
        ],
        [
          "#9 a as is followed by ['define'] = ...",
          `class C9N1 { x = a as is\n["define"] = { __T3CODE_BUILD_9_IS__: "1" } }`,
          "__T3CODE_BUILD_9_IS__",
        ],
        [
          "#9 a as abstract followed by ['define'] = ...",
          `class C9N2 { x = b as abstract\n["define"] = { __T3CODE_BUILD_9_ABS__: "1" } }`,
          "__T3CODE_BUILD_9_ABS__",
        ],
        [
          "#9 bare instanceof member followed by ['define'] = ...",
          `class C9N3 { instanceof\n["define"] = { __T3CODE_BUILD_9_INSTOF__: "1" } }`,
          "__T3CODE_BUILD_9_INSTOF__",
        ],
        [
          "#9 typed instanceof member followed by ['define'] = ...",
          `class C9N4 { instanceof: { ["define"]: string }\n["define"] = { __T3CODE_BUILD_9_INSTOF_T__: "1" } }`,
          "__T3CODE_BUILD_9_INSTOF_T__",
        ],
        [
          "#10 nested generic cast of runtime object",
          `const g10n1 = <(<U>(a: U) => { ["define"]: string })>({ ["define"]: { __T3CODE_BUILD_10_CAST__: "1" } });`,
          "__T3CODE_BUILD_10_CAST__",
        ],
        [
          "#10 nested generic call argument",
          `const g10n2 = foo<<U>() => { ["define"]: string }>({ ["define"]: { __T3CODE_BUILD_10_CALL__: "1" } });`,
          "__T3CODE_BUILD_10_CALL__",
        ],
        [
          "#11 arrow returning define inside template interpolation",
          "const t11n = `${(p: { [\"define\"]: string }) => ({ [\"define\"]: { __T3CODE_BUILD_11_TPL__: \"1\" } })}`;",
          "__T3CODE_BUILD_11_TPL__",
        ],
        [
          "#11 arrow returning define after ??=",
          `let a11n: any; a11n ??= (p: { ["define"]: string }) => ({ ["define"]: { __T3CODE_BUILD_11_NULLISH__: "1" } });`,
          "__T3CODE_BUILD_11_NULLISH__",
        ],
        [
          "#11 arrow returning define after ||=",
          `let b11n: any; b11n ||= (p: { ["define"]: string }) => ({ ["define"]: { __T3CODE_BUILD_11_OR__: "1" } });`,
          "__T3CODE_BUILD_11_OR__",
        ],
        [
          "#11 arrow returning define after +=",
          `let c11n: any; c11n += (p: { ["define"]: string }) => ({ ["define"]: { __T3CODE_BUILD_11_PLUS__: "1" } });`,
          "__T3CODE_BUILD_11_PLUS__",
        ],
        [
          "#12 generic default inside parens followed by runtime arg",
          `const f12n = f<(<U = { ["define"]: string }>(u: U) => { ["define"]: U }) | null>({ ["define"]: { __T3CODE_BUILD_12_DEF__: "1" } });`,
          "__T3CODE_BUILD_12_DEF__",
        ],
        [
          "#13 foo(x)\\ntype Z = ... followed by runtime define",
          `foo(x)\ntype Z13 = { ["define"]: string }\nconst bad13a = { ["define"]: { __T3CODE_BUILD_13_ASI__: "1" } };`,
          "__T3CODE_BUILD_13_ASI__",
        ],
        [
          "#13 a as {define...} < runtime object",
          `const bad13b = a as { ["define"]: number } < ({ ["define"]: { __T3CODE_BUILD_13_LT__: "1" } } as any);`,
          "__T3CODE_BUILD_13_LT__",
        ],
      ];

      for (const [label, snippet, expectedKey] of negativeTriggerControls) {
        fs.writeFileSync(
          path.join(dir, "apps/server/vite.config.ts"),
          `${snippet}\n${baseKnown}`,
        );
        const report = checkViteConfigDefineDrift(dir, { target: "server" });
        assert.equal(report.ok, false, `Expected failure for ${label}`);
        assert.deepEqual(report.server.unresolved, [], `Unexpected unresolved for ${label}`);
        assert.deepEqual(report.server.unknownKeys, [expectedKey], `Unexpected keys for ${label}`);
      }
    });
  });

  it("enforces lexical scope shadowing, ignores ambient declare/type-only imports, handles overloads, and fails closed on TS syntax errors", () => {
    // 1. Ambient declare, import type, export type, and interface/type-alias declarations are strictly skipped
    const ambientScan = scanViteConfigDefineSource(`
      import type { Foo } from "./foo";
      import { type Bar } from "./bar";
      export type { Foo };
      export { type Bar };
      declare const publicDefine = { __T3CODE_BUILD_DECL_CONST__: "1" };
      declare function makeDecl(): { __T3CODE_BUILD_DECL_FN__: "1" };
      declare class DeclCls { ["define"] = { __T3CODE_BUILD_DECL_CLS__: "1" }; }
      declare namespace DeclNs { const o = { ["define"]: { __T3CODE_BUILD_DECL_NS__: "1" } }; }
      declare global { const o: { ["define"]: string }; }
      class RuntimeCls {
        declare ["define"] = { __T3CODE_BUILD_DECL_FIELD__: "1" };
        define: { __T3CODE_BUILD_TYPE_FIELD__: "1" };
      }
      export default { pack: { define: { __T3CODE_BUILD_CHANNEL__: "nightly" } } };
    `);
    assert.deepEqual(ambientScan.foundKeys, ["__T3CODE_BUILD_CHANNEL__"]);
    assert.deepEqual(ambientScan.unresolved, []);

    // 2. Inner shadowing of outer key constant by dynamic expression MUST fail closed (never fall back to outer!)
    const shadowedKeyScan = scanViteConfigDefineSource(`
      const COMP_KEY = "__T3CODE_BUILD_OUTER_SHOULD_NOT_LEAK__";
      function buildInner() {
        const COMP_KEY = computeDynamicKey();
        return { define: { [COMP_KEY]: "1" } };
      }
      export default { pack: { define: { __T3CODE_BUILD_CHANNEL__: "nightly" } } };
    `);
    assert.deepEqual(shadowedKeyScan.foundKeys, ["__T3CODE_BUILD_CHANNEL__"]);
    assert.ok(
      shadowedKeyScan.unresolved.some((u) => u.includes("COMP_KEY")),
      `Expected unresolved COMP_KEY when shadowed, got: ${JSON.stringify(shadowedKeyScan.unresolved)}`,
    );

    // 3. Inner parameter or uninitialized let shadowing outer `*Define` binding must fail closed
    const shadowedParamScan = scanViteConfigDefineSource(`
      const baseDefine = { __T3CODE_BUILD_OUTER_OK__: "1" };
      function wrap(baseDefine: unknown) {
        return { define: baseDefine };
      }
      {
        let baseDefine;
        const inner = { define: baseDefine };
      }
    `);
    assert.deepEqual(shadowedParamScan.foundKeys, ["__T3CODE_BUILD_OUTER_OK__"]);
    assert.ok(
      shadowedParamScan.unresolved.some((u) => u.includes('identifier "baseDefine"')),
      `Expected shadowed baseDefine unresolved, got: ${JSON.stringify(shadowedParamScan.unresolved)}`,
    );

    // 4. Inner block/function binding shadowing outer helper function without clobbering sibling scopes
    const lexicalIsolationScan = scanViteConfigDefineSource(`
      const SHARED_KEY = "__T3CODE_BUILD_OUTER__";
      function makeDef() { return { __T3CODE_BUILD_FN_OUTER__: "1" }; }
      function branchA() {
        const SHARED_KEY = "__T3CODE_BUILD_BRANCH_A__";
        const branchADefine = { [SHARED_KEY]: "1" };
        return branchADefine;
      }
      function branchB() {
        const SHARED_KEY = "__T3CODE_BUILD_BRANCH_B__";
        const branchBDefine = { [SHARED_KEY]: "1" };
        return branchBDefine;
      }
      {
        const makeDef = () => ({ __T3CODE_BUILD_INNER_FN__: "1" });
        const innerCfg = { define: makeDef() };
      }
      const outerCfg = { define: makeDef() };
    `);
    assert.deepEqual(lexicalIsolationScan.foundKeys, [
      "__T3CODE_BUILD_BRANCH_A__",
      "__T3CODE_BUILD_BRANCH_B__",
      "__T3CODE_BUILD_FN_OUTER__",
      "__T3CODE_BUILD_INNER_FN__",
    ]);
    assert.deepEqual(lexicalIsolationScan.unresolved, []);

    // 5. Function overload signatures without body do not shadow implementation body
    const overloadScan = scanViteConfigDefineSource(`
      function buildOverload(mode: "a"): Record<string, string>;
      function buildOverload(mode: "b"): Record<string, string>;
      function buildOverload(mode: string) {
        return { __T3CODE_BUILD_OVERLOAD_IMPL__: mode };
      }
      export default { pack: { define: buildOverload("a") } };
    `);
    assert.deepEqual(overloadScan.foundKeys, ["__T3CODE_BUILD_OVERLOAD_IMPL__"]);
    assert.deepEqual(overloadScan.unresolved, []);

    // 6. Local helper function with no analyzable return expression fails closed
    const noRetScan = scanViteConfigDefineSource(`
      function noReturnHelper() {
        const nested = () => ({ __T3CODE_BUILD_IGNORED__: "1" });
        void nested;
      }
      export default { pack: { define: noReturnHelper() } };
    `);
    assert.deepEqual(noRetScan.foundKeys, []);
    assert.ok(noRetScan.unresolved.some((u) => u.includes("no analyzable return")));

    // 7. Invalid TypeScript syntax fails closed on parseDiagnostics
    const syntaxErrScan = scanViteConfigDefineSource(
      `export default { pack: { define: { __T3CODE_BUILD_CHANNEL__: ;;; } } };`,
      "broken.vite.config.ts",
    );
    assert.deepEqual(syntaxErrScan.foundKeys, []);
    assert.ok(
      syntaxErrScan.unresolved.some((u) => u.includes("syntax error")),
      `Expected TypeScript syntax error failure, got: ${JSON.stringify(syntaxErrScan.unresolved)}`,
    );
  });

  it("audits shorthand { define }, post-decl mutations, BindingSlot tracking, and getters/accessors (Review 11 #1-#3)", (t) => {
    // 1. Review 11 #1: Shorthand `{ define }` with static, imported/helper, parameter, destructured, and late-assigned bindings
    const shorthandOk = scanViteConfigDefineSource(`
      const define = { __T3CODE_SHORTHAND_OK__: JSON.stringify("1") };
      export default defineConfig({ pack: { define } });
    `);
    assert.deepEqual(shorthandOk.foundKeys, ["__T3CODE_SHORTHAND_OK__"]);
    assert.deepEqual(shorthandOk.unresolved, []);

    const shorthandLate = scanViteConfigDefineSource(`
      let define;
      define = { __T3CODE_SHORTHAND_LATE__: JSON.stringify("1") };
      export default defineConfig({ pack: { define } });
    `);
    assert.deepEqual(shorthandLate.foundKeys, ["__T3CODE_SHORTHAND_LATE__"]);
    assert.deepEqual(shorthandLate.unresolved, []);

    const shorthandImportedHelper = scanViteConfigDefineSource(`
      import { withBuildDefines } from "./build-helpers.ts";
      const define = withBuildDefines({ __T3CODE_SHORTHAND_HELPER_ARG__: "1" });
      export default defineConfig({ define });
    `);
    assert.ok(shorthandImportedHelper.foundKeys.includes("__T3CODE_SHORTHAND_HELPER_ARG__"));
    assert.ok(
      shorthandImportedHelper.unresolved.some((u) => u.includes("withBuildDefines")),
      `Expected unresolved helper call for shorthand { define }, got: ${JSON.stringify(shorthandImportedHelper.unresolved)}`,
    );

    for (const [label, code] of [
      [
        "named import define",
        `import { define } from "./ext.ts"; export default defineConfig({ define });`,
      ],
      [
        "default import define",
        `import define from "./ext.ts"; export default defineConfig({ define });`,
      ],
      [
        "namespace import define",
        `import * as define from "./ext.ts"; export default defineConfig({ define });`,
      ],
      [
        "function parameter define",
        `function mk(define: Record<string, string>) { return defineConfig({ define }); }`,
      ],
      [
        "object destructured define",
        `const { define } = getCfg(); export default defineConfig({ define });`,
      ],
      [
        "array destructured define",
        `const [define] = getCfgList(); export default defineConfig({ define });`,
      ],
      [
        "catch clause var define",
        `try { risky(); } catch (define) { defineConfig({ define }); }`,
      ],
      [
        "uninitialized let define",
        `let define; export default defineConfig({ define });`,
      ],
      [
        "destructured assignment into define",
        `let define = { __T3CODE_PRE__: "1" }; ({ define } = externalObj); export default defineConfig({ define });`,
      ],
    ]) {
      const scan = scanViteConfigDefineSource(code);
      assert.ok(
        scan.unresolved.length > 0,
        `Expected fail-closed unresolved for ${label}, got: ${JSON.stringify(scan)}`,
      );
    }

    // 2. Review 11 #2: Post-declaration property mutations, Object.assign statements, Object/Reflect.defineProperty,
    //    Object.defineProperties, var redeclarations, reassigned keys/helpers, self-spreads, and non-false-alarm controls
    const postDeclOk = scanViteConfigDefineSource(`
      import { defineConfig } from "vite-plus";
      const serverDefine: Record<string, string> = { __T3CODE_BASE__: "1" };
      serverDefine.__T3CODE_DOT__ = "2";
      serverDefine["__T3CODE_BRACKET__"] = "3";
      Object.assign(serverDefine, { __T3CODE_OBJ_ASSIGN_STMT__: "4" });
      Object.defineProperty(serverDefine, "__T3CODE_OBJ_DEFPROP__", { value: JSON.stringify("5") });
      Reflect.defineProperty(serverDefine, "__T3CODE_REFLECT_DEFPROP__", { value: JSON.stringify("6") });
      Object.defineProperties(serverDefine, {
        __T3CODE_OBJ_DEFPROPS__: { value: JSON.stringify("7") },
      });

      const config: any = { pack: {} };
      config.define = { __T3CODE_CFG_DOT__: "8" };
      config["define"] = { __T3CODE_CFG_BRACKET__: "9" };
      config.define ??= { __T3CODE_CFG_NULLISH__: "10" };
      config.define.__T3CODE_CFG_DEEP__ = "11";
      Object.assign(config.define, { __T3CODE_CFG_ASSIGN__: "12" });
      Object.defineProperty(config, "define", { value: { __T3CODE_CFG_DEFPROP_VAL__: "13" } });
      Object.defineProperty(config, "define", { get: () => ({ __T3CODE_CFG_DEFPROP_ARROW__: "14" }) });
      Object.defineProperty(config, "define", { get() { return { __T3CODE_CFG_DEFPROP_METHOD__: "15" }; } });
      Object.defineProperty(config, "define", { get value() { return { __T3CODE_CFG_DEFPROP_GETTER__: "16" }; } });
      Reflect.defineProperty(config, "define", { value: { __T3CODE_CFG_REFLECT__: "17" } });
      Object.defineProperties(config, {
        define: { value: { __T3CODE_CFG_DEFPROPS__: "18" } },
      });
      Object.defineProperty(config.define, "__T3CODE_CFG_DEF_TARGET__", { value: "19" });

      let reAssignDefine = { __T3CODE_REASSIGN_1__: "1" };
      reAssignDefine = { __T3CODE_REASSIGN_2__: "2" };

      var varRedecl = { __T3CODE_VAR_1__: "1" };
      var varRedecl = { __T3CODE_VAR_2__: "2" };

      let dynKey = "__T3CODE_LET_KEY_1__";
      dynKey = "__T3CODE_LET_KEY_2__";

      let mkHelper = () => ({ __T3CODE_LET_FN_1__: "1" });
      mkHelper = () => ({ __T3CODE_LET_FN_2__: "2" });

      let selfSpread = { __T3CODE_SELF_1__: "1" };
      selfSpread = { ...selfSpread, __T3CODE_SELF_2__: "2" };

      export default defineConfig({
        pack: {
          define: {
            ...varRedecl,
            ...mkHelper(),
            ...selfSpread,
            [dynKey]: "1",
          },
        },
      });
    `);
    assert.deepEqual(postDeclOk.unresolved, []);
    assert.deepEqual(postDeclOk.foundKeys, [
      "__T3CODE_BASE__",
      "__T3CODE_BRACKET__",
      "__T3CODE_CFG_ASSIGN__",
      "__T3CODE_CFG_BRACKET__",
      "__T3CODE_CFG_DEEP__",
      "__T3CODE_CFG_DEFPROPS__",
      "__T3CODE_CFG_DEFPROP_ARROW__",
      "__T3CODE_CFG_DEFPROP_GETTER__",
      "__T3CODE_CFG_DEFPROP_METHOD__",
      "__T3CODE_CFG_DEFPROP_VAL__",
      "__T3CODE_CFG_DEF_TARGET__",
      "__T3CODE_CFG_DOT__",
      "__T3CODE_CFG_NULLISH__",
      "__T3CODE_CFG_REFLECT__",
      "__T3CODE_DOT__",
      "__T3CODE_LET_FN_1__",
      "__T3CODE_LET_FN_2__",
      "__T3CODE_LET_KEY_1__",
      "__T3CODE_LET_KEY_2__",
      "__T3CODE_OBJ_ASSIGN_STMT__",
      "__T3CODE_OBJ_DEFPROPS__",
      "__T3CODE_OBJ_DEFPROP__",
      "__T3CODE_REASSIGN_1__",
      "__T3CODE_REASSIGN_2__",
      "__T3CODE_REFLECT_DEFPROP__",
      "__T3CODE_SELF_1__",
      "__T3CODE_SELF_2__",
      "__T3CODE_VAR_1__",
      "__T3CODE_VAR_2__",
    ]);

    for (const [label, code] of [
      [
        "serverDefine[dyn] = 1",
        `const serverDefine: Record<string, string> = { __T3CODE_A__: "1" }; serverDefine[dynKey] = "2";`,
      ],
      [
        "Object.assign(serverDefine, unknownSrc)",
        `import { ext } from "./ext.ts"; const serverDefine: Record<string, string> = { __T3CODE_A__: "1" }; Object.assign(serverDefine, ext);`,
      ],
      [
        "Object.defineProperty(serverDefine, dynKey, ...)",
        `const serverDefine: Record<string, string> = { __T3CODE_A__: "1" }; Object.defineProperty(serverDefine, dynKey, { value: "1" });`,
      ],
      [
        "Reflect.defineProperty(serverDefine, dynKey, ...)",
        `const serverDefine: Record<string, string> = { __T3CODE_A__: "1" }; Reflect.defineProperty(serverDefine, dynKey, { value: "1" });`,
      ],
      [
        "Object.defineProperties(serverDefine, { [dynKey]: ... })",
        `const serverDefine: Record<string, string> = { __T3CODE_A__: "1" }; Object.defineProperties(serverDefine, { [dynKey]: { value: "1" } });`,
      ],
      [
        "Object.defineProperty(config, 'define', dynDesc)",
        `const cfg: any = {}; Object.defineProperty(cfg, "define", dynDesc);`,
      ],
      [
        "Object.defineProperty(config.define, dynKey, ...)",
        `const cfg: any = { define: {} }; Object.defineProperty(cfg.define, dynKey, { value: "1" });`,
      ],
      [
        "config.define = importedVal",
        `import { ext } from "./ext.ts"; const cfg: any = {}; cfg.define = ext;`,
      ],
      [
        "serverDefine reassigned to importedVal",
        `import { ext } from "./ext.ts"; let serverDefine: any = { __T3CODE_A__: "1" }; serverDefine = ext;`,
      ],
      [
        "let k += suffix",
        `let k = "__T3CODE_"; k += "END__"; export default { define: { [k]: "1" } };`,
      ],
      [
        "let mk reassigned to importedFn",
        `import { extFn } from "./ext.ts"; let mk = () => ({ __T3CODE_A__: "1" }); mk = extFn; export default { define: mk() };`,
      ],
    ]) {
      const scan = scanViteConfigDefineSource(code);
      assert.ok(
        scan.unresolved.length > 0,
        `Expected fail-closed unresolved for ${label}, got: ${JSON.stringify(scan)}`,
      );
    }

    // 3. Review 11 #3: Getters, setters, and methods inside define objects, plus `get define()` on objects & classes
    const gettersOk = scanViteConfigDefineSource(`
      const COMP_GET = "__T3CODE_GET_COMP__";
      export default {
        pack: {
          define: {
            get __T3CODE_GET_PROP__() { return JSON.stringify("1"); },
            set __T3CODE_SET_PROP__(_v: string) {},
            __T3CODE_METHOD_PROP__() { return "3"; },
            get [COMP_GET]() { return "4"; },
          },
          get define() {
            return { __T3CODE_OBJ_GET_DEFINE__: "5" };
          },
        },
      };
      class ClassWithGetter {
        get define() {
          return { __T3CODE_CLS_GET_DEFINE__: "6" };
        }
      }
      const ExprWithGetter = class {
        static get define() {
          return { __T3CODE_CLSEXPR_GET_DEFINE__: "7" };
        }
      };
    `);
    assert.deepEqual(gettersOk.unresolved, []);
    assert.deepEqual(gettersOk.foundKeys, [
      "__T3CODE_CLSEXPR_GET_DEFINE__",
      "__T3CODE_CLS_GET_DEFINE__",
      "__T3CODE_GET_COMP__",
      "__T3CODE_GET_PROP__",
      "__T3CODE_METHOD_PROP__",
      "__T3CODE_OBJ_GET_DEFINE__",
      "__T3CODE_SET_PROP__",
    ]);

    const dynGetterScan = scanViteConfigDefineSource(`
      export default { pack: { define: { get [dynKey]() { return "1"; } } } };
    `);
    assert.ok(dynGetterScan.unresolved.length > 0);

    const getterReturningDynScan = scanViteConfigDefineSource(`
      import { ext } from "./ext.ts";
      export default { pack: { get define() { return ext; } } };
    `);
    assert.ok(getterReturningDynScan.unresolved.length > 0);

    // 4. Live worktree clean pass (supports both pre-6600 and 6600+ repos with 0 warnings)
    const liveDirs =
      EXPLICIT_TEST_WORKTREE_DIR !== null
        ? [resolveRealRepoDir(t)]
        : [...new Set([PATCHED_WORKTREE, "/home/frontstreet/dev/t3code"])];
    const maxKnownServerKeys =
      KNOWN_SERVER_DEFINE_KEYS.size + KNOWN_SERVER_SOURCE_DEFINE_KEYS.size;
    let checkedLiveCount = 0;
    for (const liveDir of liveDirs) {
      if (
        !liveDir ||
        !fs.existsSync(path.join(liveDir, "apps/server/vite.config.ts")) ||
        !fs.existsSync(path.join(liveDir, "apps/desktop/vite.config.ts"))
      ) {
        t.diagnostic(`Skipping live define-drift check for absent worktree: ${liveDir}`);
        continue;
      }
      checkedLiveCount += 1;
      const liveReport = checkViteConfigDefineDrift(liveDir);
      assert.equal(liveReport.ok, true, `${liveDir}: ${liveReport.errors.join("; ")}`);
      assert.ok(
        liveReport.server.foundKeys.length >= KNOWN_SERVER_DEFINE_KEYS.size &&
          liveReport.server.foundKeys.length <= maxKnownServerKeys,
        `${liveDir}: unexpected server define key count ${liveReport.server.foundKeys.length}`,
      );
      assert.deepEqual(liveReport.server.unknownKeys, [], liveDir);
      assert.deepEqual(liveReport.server.missingKeys, [], liveDir);
      assert.deepEqual(liveReport.server.missingSourceKeys, [], liveDir);
      assert.equal(liveReport.desktop.foundKeys.length, KNOWN_DESKTOP_DEFINE_KEYS.size, liveDir);
      assert.deepEqual(liveReport.desktop.unknownKeys, [], liveDir);
      assert.deepEqual(liveReport.desktop.missingKeys, [], liveDir);
      assert.deepEqual(liveReport.warnings, [], liveDir);
      assert.deepEqual(liveReport.server.unresolved, [], liveDir);
      assert.deepEqual(liveReport.desktop.unresolved, [], liveDir);
    }
    if (checkedLiveCount === 0) {
      t.diagnostic("No live T3 Code worktree found for Review 11 live define-drift check");
    }
  });

  it("closes Review 12 #1 alias, helper, wrapped-target, destructure, Reflect.set, defineProperties, ctor param prop, and __defineGetter__ gaps with zero false positives", (t) => {
    // 1. Standalone triggers that MUST statically detect the injected define key with unresolved: []
    const detectedTriggers = [
      [
        "alias publicConfigDefine -> defs.KEY",
        `
          const publicConfigDefine: any = { __T3CODE_BUILD_CLERK_PUBLISHABLE_KEY__: "" };
          const defs = publicConfigDefine;
          defs.__T3CODE_ALIAS_KEY__ = JSON.stringify("1");
          export default { pack: [{ define: publicConfigDefine }] };
        `,
        ["__T3CODE_ALIAS_KEY__", "__T3CODE_BUILD_CLERK_PUBLISHABLE_KEY__"],
      ],
      [
        "alias config.pack.define -> defs.KEY",
        `
          const config: any = { pack: { define: { __T3CODE_BUILD_CHANNEL__: "nightly" } } };
          const defs = config.pack.define;
          defs.__T3CODE_PACK_ALIAS__ = "1";
          export default config;
        `,
        ["__T3CODE_BUILD_CHANNEL__", "__T3CODE_PACK_ALIAS__"],
      ],
      [
        "(config.pack.define ??= {}).KEY = ...",
        `
          const config: any = { pack: {} };
          (config.pack.define ??= {}).__T3CODE_NULLISH_WRAP__ = "1";
          export default config;
        `,
        ["__T3CODE_NULLISH_WRAP__"],
      ],
      [
        "Object.assign((config.pack.define ??= {}), {...})",
        `
          const config: any = { pack: {} };
          Object.assign((config.pack.define ??= {}), { __T3CODE_ASSIGN_NULLISH__: "1" });
          export default config;
        `,
        ["__T3CODE_ASSIGN_NULLISH__"],
      ],
      [
        "const { define } = config.pack; define.KEY = ...",
        `
          const config: any = { pack: { define: { __T3CODE_BUILD_CHANNEL__: "nightly" } } };
          const { define } = config.pack;
          define.__T3CODE_DESTRUCT_PACK__ = "1";
          export default config;
        `,
        ["__T3CODE_BUILD_CHANNEL__", "__T3CODE_DESTRUCT_PACK__"],
      ],
      [
        "const { [CONST_DEF]: defs = defaultExpr } = cfg; defs.KEY = ...",
        `
          const CONST_DEF = "define";
          const { [CONST_DEF]: defs = { __T3CODE_DESTRUCT_DEFAULT__: "1" } } = getCfg();
          defs.__T3CODE_DESTRUCT_CONST__ = "2";
        `,
        ["__T3CODE_DESTRUCT_CONST__", "__T3CODE_DESTRUCT_DEFAULT__"],
      ],
      [
        "assignment destructuring ({ define: d } = cfg); d.KEY = ...",
        `
          let d: any;
          ({ define: d = { __T3CODE_ASSIGN_DESTRUCT_DEF__: "1" } } = getCfg());
          d.__T3CODE_ASSIGN_DESTRUCT_MUT__ = "2";
        `,
        ["__T3CODE_ASSIGN_DESTRUCT_DEF__", "__T3CODE_ASSIGN_DESTRUCT_MUT__"],
      ],
      [
        "plugin hook config({ define }) { define.KEY = ... }",
        `
          export default {
            plugins: [{
              name: "inject-plugin",
              config({ define }: any) {
                define.__T3CODE_PLUGIN_HOOK__ = JSON.stringify("1");
              },
            }],
            pack: { define: { __T3CODE_BUILD_CHANNEL__: "nightly" } },
          };
        `,
        ["__T3CODE_BUILD_CHANNEL__", "__T3CODE_PLUGIN_HOOK__"],
      ],
      [
        "Reflect.set on target and for define",
        `
          const publicConfigDefine: any = { __T3CODE_BUILD_CLERK_PUBLISHABLE_KEY__: "" };
          Reflect.set(publicConfigDefine, "__T3CODE_REFLECT_SET_TARGET__", "1");
          const cfg: any = {};
          Reflect.set(cfg, "define", { __T3CODE_REFLECT_SET_DEF__: "2" });
          Reflect.set.call(null, publicConfigDefine, "__T3CODE_REFLECT_SET_CALL__", "3");
        `,
        [
          "__T3CODE_BUILD_CLERK_PUBLISHABLE_KEY__",
          "__T3CODE_REFLECT_SET_CALL__",
          "__T3CODE_REFLECT_SET_DEF__",
          "__T3CODE_REFLECT_SET_TARGET__",
        ],
      ],
      [
        "globalThis.Object.assign / global.Reflect.defineProperty / self.Object / window.Object",
        `
          const publicConfigDefine: any = { __T3CODE_A__: "1" };
          globalThis.Object.assign(publicConfigDefine, { __T3CODE_GT_ASSIGN__: "2" });
          global.Object["assign"](publicConfigDefine, { __T3CODE_G_BRACKET__: "3" });
          self.Object.defineProperty(publicConfigDefine, "__T3CODE_SELF_DP__", { value: "4" });
          window.Reflect.defineProperty(publicConfigDefine, "__T3CODE_WIN_RDP__", { value: "5" });
        `,
        [
          "__T3CODE_A__",
          "__T3CODE_GT_ASSIGN__",
          "__T3CODE_G_BRACKET__",
          "__T3CODE_SELF_DP__",
          "__T3CODE_WIN_RDP__",
        ],
      ],
      [
        "destructured assign & aliased Object/Reflect methods",
        `
          const { assign: a } = globalThis.Object;
          const O = Object;
          const { defineProperty: dp } = O;
          const set = Reflect.set;
          const publicConfigDefine: any = { __T3CODE_A__: "1" };
          a(publicConfigDefine, { __T3CODE_DESTR_ASSIGN__: "2" });
          dp(publicConfigDefine, "__T3CODE_ALIAS_DP__", { value: "3" });
          set(publicConfigDefine, "__T3CODE_ALIAS_SET__", "4");
        `,
        [
          "__T3CODE_A__",
          "__T3CODE_ALIAS_DP__",
          "__T3CODE_ALIAS_SET__",
          "__T3CODE_DESTR_ASSIGN__",
        ],
      ],
      [
        "Object.assign.call",
        `
          const publicConfigDefine: any = { __T3CODE_A__: "1" };
          Object.assign.call(null, publicConfigDefine, { __T3CODE_ASSIGN_CALL__: "2" });
        `,
        ["__T3CODE_A__", "__T3CODE_ASSIGN_CALL__"],
      ],
      [
        "Object.assign(x, {}).KEY = ... and conditional/comma targets",
        `
          const x: any = { __T3CODE_A__: "1" };
          Object.assign(x, {}).__T3CODE_CHAIN_ASSIGN__ = "2";
          (cond ? x : (0, x)).__T3CODE_COND_COMMA__ = "3";
          export default { pack: { define: x } };
        `,
        ["__T3CODE_A__", "__T3CODE_CHAIN_ASSIGN__", "__T3CODE_COND_COMMA__"],
      ],
      [
        "Object.defineProperties(c, descs) with variable, spread, and getter define",
        `
          const c: any = {};
          const inner = { __T3CODE_DEFPROPS_INNER__: "1" };
          const baseDescs = { get define() { return { value: inner }; } };
          const descs = { ...baseDescs };
          Object.defineProperties(c, descs);

          const c2: any = {};
          const descs2: any = {};
          descs2.define = { value: { __T3CODE_DEFPROPS_PROP__: "2" } };
          Object.defineProperties(c2, descs2);

          const targetDefs: any = { __T3CODE_A__: "1" };
          const keyMap: any = {};
          keyMap.__T3CODE_DEFPROPS_MAP__ = { value: "3" };
          Object.defineProperties(targetDefs, cond ? keyMap : Object.assign({}, { __T3CODE_DEFPROPS_COND__: { value: "4" } }));
          export default { pack: { define: targetDefs } };
        `,
        [
          "__T3CODE_A__",
          "__T3CODE_DEFPROPS_COND__",
          "__T3CODE_DEFPROPS_INNER__",
          "__T3CODE_DEFPROPS_MAP__",
          "__T3CODE_DEFPROPS_PROP__",
        ],
      ],
      [
        "constructor parameter property define with initializer and new Cls(arg)",
        `
          class Cfg {
            constructor(public define = { __T3CODE_CTOR_DEF__: "1" }) {}
          }
          new Cfg({ __T3CODE_CTOR_ARG__: "2" });
        `,
        ["__T3CODE_CTOR_ARG__", "__T3CODE_CTOR_DEF__"],
      ],
      [
        "__defineGetter__ / __defineSetter__ direct, bracket, and Object.prototype.call",
        `
          const publicConfigDefine: any = { __T3CODE_A__: "1" };
          publicConfigDefine.__defineGetter__("__T3CODE_DG_DIRECT__", () => "2");
          publicConfigDefine["__defineSetter__"]("__T3CODE_DS_BRACKET__", () => {});
          Object.prototype.__defineGetter__.call(publicConfigDefine, "__T3CODE_DG_CALL__", () => "3");
          const cfg: any = {};
          cfg.__defineGetter__("define", () => ({ __T3CODE_DG_DEFINE__: "4" }));
        `,
        [
          "__T3CODE_A__",
          "__T3CODE_DG_CALL__",
          "__T3CODE_DG_DEFINE__",
          "__T3CODE_DG_DIRECT__",
          "__T3CODE_DS_BRACKET__",
        ],
      ],
    ];

    for (const [label, code, expectedKeys] of detectedTriggers) {
      const scan = scanViteConfigDefineSource(code);
      assert.deepEqual(scan.unresolved, [], `${label} unexpected unresolved: ${JSON.stringify(scan.unresolved)}`);
      assert.deepEqual(scan.foundKeys, [...expectedKeys].sort(), label);
    }

    // 2. Fail-closed escape, indirect-call, dynamic-key, and uninitialized-ctor-param-prop triggers
    const failClosedTriggers = [
      [
        "local mutator addFlags(publicConfigDefine)",
        `const publicConfigDefine: any = { __T3CODE_A__: "1" }; function addFlags(d: any) { d.__T3CODE_B__ = "2"; } addFlags(publicConfigDefine);`,
      ],
      [
        "imported mutator extMutate(publicConfigDefine)",
        `import { extMutate } from "./ext.ts"; const publicConfigDefine: any = { __T3CODE_A__: "1" }; extMutate(publicConfigDefine);`,
      ],
      [
        "for (const d of [publicConfigDefine]) d.KEY = ...",
        `const publicConfigDefine: any = { __T3CODE_A__: "1" }; for (const d of [publicConfigDefine]) { d.__T3CODE_B__ = "2"; }`,
      ],
      [
        "Object.assign.apply",
        `const publicConfigDefine: any = { __T3CODE_A__: "1" }; Object.assign.apply(null, [publicConfigDefine, { __T3CODE_B__: "2" }]);`,
      ],
      [
        "Object.assign.bind",
        `const publicConfigDefine: any = { __T3CODE_A__: "1" }; Object.assign.bind(null, publicConfigDefine)({ __T3CODE_B__: "2" });`,
      ],
      [
        "Reflect.set with dynamic key",
        `const cfg: any = {}; Reflect.set(cfg, dynKey, "2");`,
      ],
      [
        "__defineGetter__ with dynamic key",
        `const cfg: any = {}; cfg.__defineGetter__(dynKey, () => "2");`,
      ],
      [
        "__defineGetter__.apply",
        `const publicConfigDefine: any = { __T3CODE_A__: "1" }; Object.prototype.__defineGetter__.apply(publicConfigDefine, ["__T3CODE_B__", () => "2"]);`,
      ],
      [
        "Object.defineProperties with unresolved variable",
        `const c: any = {}; Object.defineProperties(c, unknownDescs);`,
      ],
      [
        "constructor parameter property define without static initializer",
        `class Cfg { constructor(public define: any) {} }`,
      ],
      [
        "function getDefs() { return publicConfigDefine; }",
        `const publicConfigDefine = { __T3CODE_A__: "1" }; function getDefs() { return publicConfigDefine; } export default { pack: { define: getDefs() } };`,
      ],
      [
        "const d = makeDefs(); d.KEY = 1",
        `function makeDefs() { const localDefine = { __T3CODE_A__: "1" }; return localDefine; } const d = makeDefs(); d.__T3CODE_B__ = "2";`,
      ],
      [
        "export const / export { publicConfigDefine } / export default publicConfigDefine",
        `const publicConfigDefine = { __T3CODE_A__: "1" }; export { publicConfigDefine };`,
      ],
      [
        "holder.ref = publicConfigDefine (non-define property store)",
        `const publicConfigDefine = { __T3CODE_A__: "1" }; const holder: any = {}; holder.ref = publicConfigDefine;`,
      ],
      [
        "new Proxy(publicConfigDefine, {})",
        `const publicConfigDefine = { __T3CODE_A__: "1" }; const p = new Proxy(publicConfigDefine, {});`,
      ],
      [
        "unmodeled wrapped target getWrap(publicConfigDefine).KEY = ...",
        `const publicConfigDefine = { __T3CODE_A__: "1" }; getWrap(publicConfigDefine).__T3CODE_B__ = "2";`,
      ],
    ];

    for (const [label, code] of failClosedTriggers) {
      const scan = scanViteConfigDefineSource(code);
      assert.ok(
        scan.unresolved.length > 0,
        `Expected fail-closed unresolved for ${label}, got: ${JSON.stringify(scan)}`,
      );
    }

    // 3. Clean controls: non-mutating reads, local define: helper, non-define Object.assign/Reflect.set
    const cleanControls = [
      [
        "non-mutating read-only contexts on publicConfigDefine and config.pack.define",
        `
          const publicConfigDefine = { __T3CODE_BUILD_CHANNEL__: "nightly" };
          const cfg = { pack: { define: publicConfigDefine } };
          const t = typeof publicConfigDefine;
          const b = !publicConfigDefine;
          const v = void publicConfigDefine;
          const eq = publicConfigDefine === null || cfg.pack.define !== undefined;
          if (publicConfigDefine && cfg.pack.define) {
            const x = publicConfigDefine.__T3CODE_BUILD_CHANNEL__;
            const y = cfg.pack.define.__T3CODE_BUILD_CHANNEL__;
            void x; void y;
          }
          export default cfg;
        `,
        ["__T3CODE_BUILD_CHANNEL__"],
      ],
      [
        "local helper returning inner define slot called only in define: position",
        `
          function makeLocal() {
            const localDefine: any = { __T3CODE_BUILD_CHANNEL__: "nightly" };
            localDefine.__T3CODE_TELEMETRY_CHANNEL__ = "nightly";
            return localDefine;
          }
          export default { pack: { define: makeLocal() } };
        `,
        ["__T3CODE_BUILD_CHANNEL__", "__T3CODE_TELEMETRY_CHANNEL__"],
      ],
      [
        "unrelated Object.assign(otherObj, { foo: process.env.FOO }) and Reflect.set(otherObj, 'foo', 1)",
        `
          const otherObj: any = {};
          Object.assign(otherObj, { foo: process.env.FOO });
          Reflect.set(otherObj, "foo", 1);
          export default { pack: { define: { __T3CODE_BUILD_CHANNEL__: "nightly" } } };
        `,
        ["__T3CODE_BUILD_CHANNEL__"],
      ],
    ];

    for (const [label, code, expectedKeys] of cleanControls) {
      const scan = scanViteConfigDefineSource(code);
      assert.deepEqual(scan.unresolved, [], `${label}: ${JSON.stringify(scan.unresolved)}`);
      assert.deepEqual(scan.foundKeys, expectedKeys, label);
    }

    // 4. Copies of real server and desktop vite.config.ts with Review 12 #1 triggers injected
    const realRepoDir = resolveRealRepoDir(t);
    if (realRepoDir) {
      const realServerSrc = fs.readFileSync(
        path.join(realRepoDir, "apps/server/vite.config.ts"),
        "utf8",
      );
      const realDesktopSrc = fs.readFileSync(
        path.join(realRepoDir, "apps/desktop/vite.config.ts"),
        "utf8",
      );

      withTempDir((dir) => {
        fs.mkdirSync(path.join(dir, "apps/server"), { recursive: true });
        fs.mkdirSync(path.join(dir, "apps/desktop"), { recursive: true });

        // Clean baseline copies + clean read-only probe pass
        fs.writeFileSync(
          path.join(dir, "apps/server/vite.config.ts"),
          realServerSrc,
        );
        fs.writeFileSync(
          path.join(dir, "apps/desktop/vite.config.ts"),
          `${realDesktopSrc}\nconst _roOk = typeof publicConfigDefine === "object" && Boolean(publicConfigDefine.__T3CODE_BUILD_CLERK_PUBLISHABLE_KEY__);\nvoid _roOk;\n`,
        );
        const cleanCopyReport = checkViteConfigDefineDrift(dir);
        assert.equal(cleanCopyReport.ok, true, cleanCopyReport.errors.join("; "));

        const desktopMutatingSnippets = [
          ["alias publicConfigDefine", `const defs = publicConfigDefine; defs.__T3CODE_INJECTED__ = "1";`],
          ["local mutator addFlags(publicConfigDefine)", `function addFlags(d: any) { d.__T3CODE_INJECTED__ = "1"; } addFlags(publicConfigDefine);`],
          ["imported mutator extMutate(publicConfigDefine)", `import { extMutate } from "./ext.ts"; extMutate(publicConfigDefine);`],
          ["for..of [publicConfigDefine]", `for (const d of [publicConfigDefine]) { d.__T3CODE_INJECTED__ = "1"; }`],
          ["globalThis.Object.assign", `globalThis.Object.assign(publicConfigDefine, { __T3CODE_INJECTED__: "1" });`],
          ["destructured assign", `const { assign: a } = Object; a(publicConfigDefine, { __T3CODE_INJECTED__: "1" });`],
          ["Object.assign.call", `Object.assign.call(null, publicConfigDefine, { __T3CODE_INJECTED__: "1" });`],
          ["Object.assign.apply", `Object.assign.apply(null, [publicConfigDefine, { __T3CODE_INJECTED__: "1" }]);`],
          ["Object.assign.bind", `Object.assign.bind(null, publicConfigDefine)({ __T3CODE_INJECTED__: "1" });`],
          ["Reflect.set", `Reflect.set(publicConfigDefine, "__T3CODE_INJECTED__", "1");`],
          ["__defineGetter__", `publicConfigDefine.__defineGetter__("__T3CODE_INJECTED__", () => "1");`],
          ["Object.prototype.__defineSetter__.call", `Object.prototype.__defineSetter__.call(publicConfigDefine, "__T3CODE_INJECTED__", () => {});`],
        ];
        for (const [label, snippet] of desktopMutatingSnippets) {
          fs.writeFileSync(
            path.join(dir, "apps/desktop/vite.config.ts"),
            `${realDesktopSrc}\n${snippet}\n`,
          );
          const rep = checkViteConfigDefineDrift(dir, { target: "desktop" });
          assert.equal(rep.ok, false, `Expected desktop drift rejection for ${label}`);
        }

        const serverMutatingSnippets = [
          ["const defs = config.pack.define", `const cfg: any = { pack: { define: {} } }; const defs = cfg.pack.define; defs.__T3CODE_INJECTED__ = "1";`],
          ["(config.pack.define ??= {}).KEY", `const cfg: any = { pack: {} }; (cfg.pack.define ??= {}).__T3CODE_INJECTED__ = "1";`],
          ["Object.assign((config.pack.define ??= {}), ...)", `const cfg: any = { pack: {} }; Object.assign((cfg.pack.define ??= {}), { __T3CODE_INJECTED__: "1" });`],
          ["const { define } = config.pack", `const cfg: any = { pack: {} }; const { define } = cfg.pack; define.__T3CODE_INJECTED__ = "1";`],
          ["plugin config({ define })", `const p = { name: "x", config({ define }: any) { define.__T3CODE_INJECTED__ = "1"; } };`],
          ["Object.defineProperties(c, descs)", `const c: any = {}; const descs = { define: { value: { __T3CODE_INJECTED__: "1" } } }; Object.defineProperties(c, descs);`],
          ["ctor param property define", `class C { constructor(public define = { __T3CODE_INJECTED__: "1" }) {} }`],
        ];
        for (const [label, snippet] of serverMutatingSnippets) {
          fs.writeFileSync(
            path.join(dir, "apps/server/vite.config.ts"),
            `${realServerSrc}\n${snippet}\n`,
          );
          const rep = checkViteConfigDefineDrift(dir, { target: "server" });
          assert.equal(rep.ok, false, `Expected server drift rejection for ${label}`);
        }
      });
    }
  });

  it("closes Review 13 #1-#3 chained =, const-obj/enum keys, incomplete bracket/destructuring keys, container meta-calls, accessor this, and inherited ctor param classes with zero false positives", (t) => {
    // 1. Standalone detected triggers (must statically find every injected key with unresolved: [])
    const detectedTriggers = [
      [
        "chained = on cfg.pack.define = shared = { ... }; shared.KEY = ...",
        `
          const cfg: any = { pack: {} };
          let shared: any;
          cfg.pack.define = shared = { __T3CODE_CHAIN_A__: "1" };
          shared.__T3CODE_CHAIN_B__ = "2";
          export default cfg;
        `,
        ["__T3CODE_CHAIN_A__", "__T3CODE_CHAIN_B__"],
      ],
      [
        "const b = (a = { ... }); a.KEY = ...; define: b",
        `
          let a: any;
          const b = (a = { __T3CODE_PAR_A__: "1" });
          a.__T3CODE_PAR_B__ = "2";
          export default { pack: { define: b } };
        `,
        ["__T3CODE_PAR_A__", "__T3CODE_PAR_B__"],
      ],
      [
        "const bDefine = (a = { ... }) / (a ??= { ... }) / (0, a = { ... })",
        `
          let a1: any, a2: any, a3: any;
          const b1Define = (a1 = { __T3CODE_DN_EQ1__: "1" });
          a1.__T3CODE_DN_EQ2__ = "2";
          const b2Define = (a2 ??= { __T3CODE_DN_NUL1__: "3" });
          a2.__T3CODE_DN_NUL2__ = "4";
          const b3Define = (0, a3 = { __T3CODE_DN_COM1__: "5" });
          a3.__T3CODE_DN_COM2__ = "6";
        `,
        [
          "__T3CODE_DN_COM1__",
          "__T3CODE_DN_COM2__",
          "__T3CODE_DN_EQ1__",
          "__T3CODE_DN_EQ2__",
          "__T3CODE_DN_NUL1__",
          "__T3CODE_DN_NUL2__",
        ],
      ],
      [
        "const mk = () => { const keep = { ... }; return keep; } (inner-scoped per Rule 7; outer keep moved to Review 14 fail-closed)",
        `
          const mk = () => {
            const keep = { __T3CODE_MK_A__: "1" };
            keep.__T3CODE_MK_B__ = "2";
            return keep;
          };
          export default { pack: { define: mk() } };
        `,
        ["__T3CODE_MK_A__", "__T3CODE_MK_B__"],
      ],
      [
        "deep chained = and direct .define = .define = ...",
        `
          let a: any, b: any;
          const cfg: any = { pack: {}, alt: {} };
          cfg.pack.define = a = b = { __T3CODE_DEEP_A__: "1" };
          a.__T3CODE_DEEP_B__ = "2";
          b.__T3CODE_DEEP_C__ = "3";
          cfg.alt.define = cfg.pack.define = { __T3CODE_DIR_CHAIN__: "4" };
        `,
        ["__T3CODE_DEEP_A__", "__T3CODE_DEEP_B__", "__T3CODE_DEEP_C__", "__T3CODE_DIR_CHAIN__"],
      ],
      [
        "convergence loop: alias Object.assign(d2, (leak = { ... })) -> leak2.KEY",
        `
          const d1: any = {};
          const d2 = d1;
          let leak: any;
          Object.assign(d2, (leak = { __T3CODE_CONV_A__: "1" }));
          const leak2 = leak;
          leak2.__T3CODE_CONV_B__ = "2";
          export default { pack: { define: d1 } };
        `,
        ["__T3CODE_CONV_A__", "__T3CODE_CONV_B__"],
      ],
      [
        "const object static keys across object literal, bracket write, and destructure",
        `
          const KEYS = { d: "define", k: "__T3CODE_OBJ_KEY__" } as const;
          const KEY_MAP = { D: "define", K: "__T3CODE_MAP_KEY__" } as const;
          const cfg1: any = { pack: {} };
          cfg1.pack[KEYS.d] = { [KEYS["k"]]: "1" };
          cfg1.pack[KEYS.d].__T3CODE_OBJ_BRACKET__ = "2";
          const cfg2: any = { pack: { [KEY_MAP.D]: { [KEY_MAP["K"]]: "3" } } };
          const { [KEYS.d]: defs } = cfg2;
          defs.__T3CODE_DESTRUCT_OBJKEY__ = "4";
          export default { pack: [cfg1, cfg2] };
        `,
        [
          "__T3CODE_DESTRUCT_OBJKEY__",
          "__T3CODE_MAP_KEY__",
          "__T3CODE_OBJ_BRACKET__",
          "__T3CODE_OBJ_KEY__",
        ],
      ],
      [
        "inherited ctor param prop define (1-hop, 2-hop, super, sub param prop, class expr)",
        `
          class Base {
            constructor(public define = { __T3CODE_INH_BASE__: "1" }) {}
          }
          class Derived extends Base {}
          new Derived({ __T3CODE_INH_DERIVED__: "2" });

          class TwoHopBase {
            constructor(_x: number, readonly define = { __T3CODE_2H_BASE__: "3" }) {}
          }
          class TwoHopMid extends TwoHopBase {}
          class TwoHopLeaf extends TwoHopMid {}
          new TwoHopLeaf(1, { __T3CODE_2H_LEAF__: "4" });

          class SubSuper extends Base {
            constructor() {
              super({ __T3CODE_SUPER_ARG__: "5" });
            }
          }
          new SubSuper();

          class SubPassthrough extends Base {
            constructor(public define = { __T3CODE_SUB_OWN__: "6" }) {
              super(define);
            }
          }
          new SubPassthrough({ __T3CODE_SUB_CALL__: "7" });

          const AnonBase = class {
            constructor(public define = { __T3CODE_ANON_BASE__: "8" }) {}
          };
          class AnonSub extends AnonBase {}
          new AnonSub({ __T3CODE_ANON_SUB__: "9" });

          class SubArrowSuper extends Base {
            constructor() {
              (() => super({ __T3CODE_ARROW_SUPER__: "10" }))();
            }
          }
          new SubArrowSuper();

          class StaticCreateCls {
            constructor(public define = { __T3CODE_STATIC_CTOR__: "11" }) {}
            static create() {
              return new this({ __T3CODE_STATIC_CREATE__: "12" });
            }
          }
          StaticCreateCls.create();
        `,
        [
          "__T3CODE_2H_BASE__",
          "__T3CODE_2H_LEAF__",
          "__T3CODE_ANON_BASE__",
          "__T3CODE_ANON_SUB__",
          "__T3CODE_ARROW_SUPER__",
          "__T3CODE_INH_BASE__",
          "__T3CODE_INH_DERIVED__",
          "__T3CODE_STATIC_CREATE__",
          "__T3CODE_STATIC_CTOR__",
          "__T3CODE_SUB_CALL__",
          "__T3CODE_SUB_OWN__",
          "__T3CODE_SUPER_ARG__",
        ],
      ],
    ];

    for (const [label, code, expectedKeys] of detectedTriggers) {
      const scan = scanViteConfigDefineSource(code);
      assert.deepEqual(scan.unresolved, [], `${label} unexpected unresolved: ${JSON.stringify(scan.unresolved)}`);
      assert.deepEqual(scan.foundKeys, [...expectedKeys].sort(), label);
    }

    // 2. Fail-closed triggers (Review 13 #1, #2, #3)
    const failClosedTriggers = [
      [
        "#1 chained = escape export",
        `const cfg: any = { pack: {} }; let shared: any; cfg.pack.define = shared = { __T3CODE_A__: "1" }; export { shared };`,
      ],
      [
        "#1 chained = escape to function call",
        `const cfg: any = { pack: {} }; let shared: any; cfg.pack.define = shared = { __T3CODE_A__: "1" }; extFn(shared);`,
      ],
      [
        "#1 chained = to non-identifier property holder.x",
        `const cfg: any = { pack: {} }; const holder: any = {}; cfg.pack.define = holder.x = { __T3CODE_A__: "1" };`,
      ],
      [
        "#1 chained = to array slot arr[0]",
        `const cfg: any = { pack: {} }; const arr: any[] = []; cfg.pack.define = arr[0] = { __T3CODE_A__: "1" };`,
      ],
      [
        "#1 chained = to destructuring LHS",
        `const cfg: any = { pack: {} }; let x: any; cfg.pack.define = ({ k: x } = { __T3CODE_A__: "1" });`,
      ],
      [
        "#1 convergence escape via Object.assign(d2, (leak = { ... }))",
        `const d1: any = {}; const d2 = d1; let leak: any; Object.assign(d2, (leak = { __T3CODE_A__: "1" })); extFn(leak); export default { pack: { define: d1 } };`,
      ],
      [
        "#2 imported computed property key in object literal",
        `import { EXT_KEYS } from "./ext.ts"; export default { pack: { [EXT_KEYS.d]: { __T3CODE_A__: "1" } } };`,
      ],
      [
        "#2 imported computed property key in initialized class field",
        `import { EXT_KEYS } from "./ext.ts"; class C { [EXT_KEYS.d] = { __T3CODE_A__: "1" }; }`,
      ],
      [
        "#2 imported computed property key in getter",
        `import { EXT_KEYS } from "./ext.ts"; const o = { get [EXT_KEYS.d]() { return { __T3CODE_A__: "1" }; } };`,
      ],
      [
        "#2 mutated KEYS object in computed property key",
        `const KEYS: any = { d: "define" }; KEYS.d = "other"; export default { pack: { [KEYS.d]: { __T3CODE_A__: "1" } } };`,
      ],
      [
        "#2 post-write mutation to KEYS on bracket write",
        `const KEYS: any = { d: "other" }; const cfg: any = { pack: {} }; cfg.pack[KEYS.d] = { __T3CODE_A__: "1" }; KEYS.d = "define";`,
      ],
      [
        "#2 destructuring with imported computed key (const)",
        `import { DEFINE } from "./ext.ts"; const cfg: any = {}; const { [DEFINE]: d } = cfg; d.__T3CODE_A__ = "1";`,
      ],
      [
        "#2 destructuring with imported computed key (param)",
        `import { DEFINE } from "./ext.ts"; const p = ({ [DEFINE]: d }: any) => { d.__T3CODE_A__ = "1"; };`,
      ],
      [
        "#2 destructuring assignment with imported computed key",
        `import { DEFINE } from "./ext.ts"; const cfg: any = {}; let d: any; ({ [DEFINE]: d } = cfg); d.__T3CODE_A__ = "1";`,
      ],
      [
        "#2 for..of loop variable bracket write",
        `const cfg: any = { pack: {} }; for (const k of ["define"]) { cfg.pack[k] = { __T3CODE_A__: "1" }; }`,
      ],
      [
        "#2 for..of loop variable bracket target property write",
        `const cfg: any = { pack: { define: {} } }; for (const k of ["define"]) { cfg.pack[k].__T3CODE_A__ = "1"; }`,
      ],
      [
        "#2 slot initialized from dynamic element access then mutated via propWrite",
        `import { IMPORTED_KEY } from "./ext.ts"; const cfg: any = { pack: {} }; const d = cfg.pack[IMPORTED_KEY]; d.__T3CODE_A__ = "1";`,
      ],
      [
        "#2 slot initialized from dynamic element access then mutated via Object.assign",
        `import { IMPORTED_KEY } from "./ext.ts"; const cfg: any = { pack: {} }; const d = cfg.pack[IMPORTED_KEY]; Object.assign(d, { __T3CODE_A__: "1" });`,
      ],
      [
        "#2 Object.fromEntries",
        `export default { pack: { define: Object.fromEntries([["__T3CODE_A__", "1"]]) } };`,
      ],
      [
        "#2 Object.entries",
        `const cfg: any = { pack: { define: {} } }; const e = Object.entries(cfg);`,
      ],
      [
        "#2 Object.values",
        `const cfg: any = { pack: { define: {} } }; const v = Object.values(cfg);`,
      ],
      [
        "#2 Object.getOwnPropertyDescriptor",
        `const cfg: any = { pack: { define: {} } }; const d = Object.getOwnPropertyDescriptor(cfg.pack, "define");`,
      ],
      [
        "#2 Object.getOwnPropertyDescriptors",
        `const cfg: any = { pack: { define: {} } }; const d = Object.getOwnPropertyDescriptors(cfg.pack);`,
      ],
      [
        "#2 Reflect.get",
        `const cfg: any = { pack: { define: {} } }; const d = Reflect.get(cfg.pack, "define");`,
      ],
      [
        "#2 aliased globalThis.Object['entries'].call",
        `const { entries: e } = globalThis.Object; const cfg: any = {}; e.call(Object, cfg);`,
      ],
      [
        "#2 this inside define object getter",
        `export default { pack: { define: { get __T3CODE_A__() { this.__T3CODE_B__ = "2"; return "1"; } } } };`,
      ],
      [
        "#2 this inside define object setter",
        `export default { pack: { define: { set __T3CODE_A__(v: string) { this.__T3CODE_B__ = v; } } } };`,
      ],
      [
        "#2 this inside define object method via arrow",
        `export default { pack: { define: { m() { return () => { this.__T3CODE_B__ = "2"; }; } } } };`,
      ],
      [
        "#2 this inside define object FunctionExpression property",
        `export default { pack: { define: { fn: function() { this.__T3CODE_B__ = "2"; } } } };`,
      ],
      [
        "#2 this inside Object.defineProperty descriptor getter",
        `const d: any = {}; Object.defineProperty(d, "__T3CODE_A__", { get() { this.__T3CODE_B__ = "2"; return "1"; } }); export default { pack: { define: d } };`,
      ],
      [
        "#2 this inside Object.defineProperties descriptor getter",
        `const d: any = {}; Object.defineProperties(d, { __T3CODE_A__: { get() { this.__T3CODE_B__ = "2"; return "1"; } } }); export default { pack: { define: d } };`,
      ],
      [
        "#2 this inside __defineGetter__ FunctionExpression",
        `const d: any = {}; d.__defineGetter__("__T3CODE_A__", function() { this.__T3CODE_B__ = "2"; return "1"; }); export default { pack: { define: d } };`,
      ],
      [
        "#3 Reflect.construct(Base, [...])",
        `class Base { constructor(public define = { __T3CODE_A__: "1" }) {} } Reflect.construct(Base, [{ __T3CODE_B__: "2" }]);`,
      ],
      [
        "#3 Reflect.construct(Derived, [...])",
        `class Base { constructor(public define = { __T3CODE_A__: "1" }) {} } class Derived extends Base {} Reflect.construct(Derived, [{ __T3CODE_B__: "2" }]);`,
      ],
      [
        "#3 Reflect.construct(class extends Base {}, [...])",
        `class Base { constructor(public define = { __T3CODE_A__: "1" }) {} } Reflect.construct(class extends Base {}, [{ __T3CODE_B__: "2" }]);`,
      ],
      [
        "#3 namespace object { B: Base }; new ns.B(...)",
        `class Base { constructor(public define = { __T3CODE_A__: "1" }) {} } const ns = { B: Base }; new ns.B({ __T3CODE_B__: "2" });`,
      ],
      [
        "#3 namespace property ns.B = Base; new ns.B(...)",
        `class Base { constructor(public define = { __T3CODE_A__: "1" }) {} } const ns: any = {}; ns.B = Base; new ns.B({ __T3CODE_B__: "2" });`,
      ],
      [
        "#3 destructured class alias const { B: Alias } = { B: Base }",
        `class Base { constructor(public define = { __T3CODE_A__: "1" }) {} } const { B: Alias } = { B: Base }; new Alias({ __T3CODE_B__: "2" });`,
      ],
      [
        "#3 local alias const Alias = Base; new Alias(...)",
        `class Base { constructor(public define = { __T3CODE_A__: "1" }) {} } const Alias = Base; new Alias({ __T3CODE_B__: "2" });`,
      ],
      [
        "#3 export class Base / export { Base }",
        `class Base { constructor(public define = { __T3CODE_A__: "1" }) {} } export { Base };`,
      ],
      [
        "#3 export default class { constructor(public define = ...) }",
        `export default class { constructor(public define = { __T3CODE_A__: "1" }) {} }`,
      ],
      [
        "#3 subclass own ctor super(d) forwarding param",
        `class Base { constructor(public define = { __T3CODE_A__: "1" }) {} } class Sub extends Base { constructor(d: any) { super(d); } } new Sub({ __T3CODE_B__: "2" });`,
      ],
      [
        "#3 subclass own ctor super(...args) spread",
        `class Base { constructor(public define = { __T3CODE_A__: "1" }) {} } class Sub extends Base { constructor(...args: any[]) { super(...args); } }`,
      ],
      [
        "#3 subclass arrow-wrapped super(d) param forward",
        `class Base { constructor(public define = { __T3CODE_A__: "1" }) {} } class Sub extends Base { constructor(d: any) { (() => super(d))(); } } new Sub({ __T3CODE_B__: "2" });`,
      ],
      [
        "#3 static method Reflect.construct(this, ...)",
        `class Base { constructor(public define = { __T3CODE_A__: "1" }) {} static mk() { return Reflect.construct(this, [{ __T3CODE_B__: "2" }]); } }`,
      ],
      [
        "#3 static block globalThis.Reflect alias construct(this, ...)",
        `const R = globalThis.Reflect; class Base { constructor(public define = { __T3CODE_A__: "1" }) {} static { R.construct(this, [{ __T3CODE_B__: "2" }]); } }`,
      ],
      [
        "#3 destructured Reflect.construct(Base, ...)",
        `const { construct } = Reflect; class Base { constructor(public define = { __T3CODE_A__: "1" }) {} } construct(Base, [{ __T3CODE_B__: "2" }]);`,
      ],
      [
        "#3 static method spread new this(...args)",
        `class Base { constructor(public define = { __T3CODE_A__: "1" }) {} static mk(...args: any[]) { return new this(...args); } }`,
      ],
      [
        "#3 static method leaking this",
        `class Base { constructor(public define = { __T3CODE_A__: "1" }) {} static leak() { return this; } }`,
      ],
    ];

    for (const [label, code] of failClosedTriggers) {
      const scan = scanViteConfigDefineSource(code);
      assert.ok(
        scan.unresolved.length > 0,
        `Expected fail-closed unresolved for ${label}, got: ${JSON.stringify(scan)}`,
      );
    }

    // 3. Clean controls (must have unresolved: [])
    const cleanControls = [
      [
        "numeric index array writes arr[0], arr[-1], arr[+1] and read-only dynamic element access",
        `
          const arr: any[] = [];
          arr[0] = "ok";
          arr[-1] = "ok2";
          arr[+1] = "ok3";
          const SEA_TARGETS = { "linux-x64": { platform: "linux", arch: "x64" } } as const;
          const RO_TARGETS = { "linux-x64": { platform: "linux", arch: "x64" } } as const;
          const k = process.env.T;
          const entry = k ? { ...SEA_TARGETS[k as keyof typeof SEA_TARGETS] } : undefined;
          const ro = k ? RO_TARGETS[k as keyof typeof RO_TARGETS] : undefined;
          void entry;
          void ro;
          export default { pack: { define: { __T3CODE_BUILD_CHANNEL__: "nightly" } } };
        `,
        ["__T3CODE_BUILD_CHANNEL__"],
      ],
      [
        "nested regular function inside define method using its own this",
        `
          export default {
            pack: {
              define: {
                __T3CODE_BUILD_CHANNEL__: "nightly",
                helper() {
                  function inner(this: any) { return this.x; }
                  return inner;
                },
              },
            },
          };
        `,
        ["__T3CODE_BUILD_CHANNEL__"],
      ],
    ];

    for (const [label, code, expectedKeys] of cleanControls) {
      const scan = scanViteConfigDefineSource(code);
      assert.deepEqual(scan.unresolved, [], `${label}: ${JSON.stringify(scan.unresolved)}`);
      assert.deepEqual(scan.foundKeys, expectedKeys, label);
    }

    // 4. Copies of real server & desktop vite.config.ts with Review 13 #1-#3 triggers injected
    const realRepoDir = resolveRealRepoDir(t);
    if (realRepoDir) {
      const realServerSrc = fs.readFileSync(
        path.join(realRepoDir, "apps/server/vite.config.ts"),
        "utf8",
      );
      const realDesktopSrc = fs.readFileSync(
        path.join(realRepoDir, "apps/desktop/vite.config.ts"),
        "utf8",
      );

      withTempDir((dir) => {
        fs.mkdirSync(path.join(dir, "apps/server"), { recursive: true });
        fs.mkdirSync(path.join(dir, "apps/desktop"), { recursive: true });
        fs.writeFileSync(path.join(dir, "apps/server/vite.config.ts"), realServerSrc);
        fs.writeFileSync(path.join(dir, "apps/desktop/vite.config.ts"), realDesktopSrc);
        const baselineRep = checkViteConfigDefineDrift(dir);
        assert.equal(baselineRep.ok, true, baselineRep.errors.join("; "));

        const desktopR13Injections = [
          ["chained = shared", `const cfg: any = { pack: {} }; let shared: any; cfg.pack.define = shared = { __T3CODE_INJ__: "1" }; shared.__T3CODE_INJ2__ = "2";`],
          ["for..of bracket write", `const cfg: any = { pack: {} }; for (const k of ["define"]) cfg.pack[k] = { __T3CODE_INJ__: "1" };`],
          ["Reflect.get", `Reflect.get(publicConfigDefine, "__T3CODE_BUILD_CLERK_PUBLISHABLE_KEY__");`],
          ["getter this", `const extra = { define: { get __T3CODE_BUILD_CLERK_PUBLISHABLE_KEY__() { this.__T3CODE_INJ__ = "1"; return ""; } } };`],
          ["inherited ctor param prop", `class Base { constructor(public define = {}) {} } class Derived extends Base {} new Derived({ __T3CODE_INJ__: "1" });`],
          ["Reflect.construct", `class Base { constructor(public define = {}) {} } Reflect.construct(Base, [{ __T3CODE_INJ__: "1" }]);`],
        ];
        for (const [label, snippet] of desktopR13Injections) {
          fs.writeFileSync(
            path.join(dir, "apps/desktop/vite.config.ts"),
            `${realDesktopSrc}\n${snippet}\n`,
          );
          const rep = checkViteConfigDefineDrift(dir, { target: "desktop" });
          assert.equal(rep.ok, false, `Expected desktop drift rejection for ${label}`);
        }

        const serverR13Injections = [
          ["const KEYS enum/obj", `enum K { D = "define" } const cfg: any = { pack: { [K.D]: { __T3CODE_INJ__: "1" } } };`],
          ["Object.fromEntries", `const m = Object.fromEntries([["__T3CODE_INJ__", "1"]]);`],
          ["dynamic elem slot write", `const cfg: any = { pack: {} }; const d = cfg.pack[process.env.K || "define"]; d.__T3CODE_INJ__ = "1";`],
          ["super(...) ctor param prop", `class Base { constructor(public define = {}) {} } class Sub extends Base { constructor() { super({ __T3CODE_INJ__: "1" }); } }`],
          ["ns.B = Base escape", `class Base { constructor(public define = {}) {} } const ns = { B: Base }; new ns.B({ __T3CODE_INJ__: "1" });`],
        ];
        for (const [label, snippet] of serverR13Injections) {
          fs.writeFileSync(
            path.join(dir, "apps/server/vite.config.ts"),
            `${realServerSrc}\n${snippet}\n`,
          );
          const rep = checkViteConfigDefineDrift(dir, { target: "server" });
          assert.equal(rep.ok, false, `Expected server drift rejection for ${label}`);
        }
      });
    }
  });

  it("closes Review 14 #1-#6 bidirectional chained =, read-only object/enum immutability, Object/Reflect meta-methods, dynamic element escapes, accessor fn-ref this, and tracked-class constructor/new.target/__proto__", (t) => {
    // 1. Detected / clean triggers (unresolved: [])
    const cleanAndDetected = [
      [
        "#1 const obj = (keep = { ... }); define: obj",
        `let keep: any; const obj = (keep = { __T3CODE_R14_KEEP__: "1" }); export default { pack: { define: obj } };`,
        ["__T3CODE_R14_KEEP__"],
      ],
      [
        "#1 define: (b = { ... }) and b.KEY = ...",
        `let b: any; export default { pack: { define: (b = { __T3CODE_R14_DEF_A__: "1" }) } }; b.__T3CODE_R14_DEF_B__ = "2";`,
        ["__T3CODE_R14_DEF_A__", "__T3CODE_R14_DEF_B__"],
      ],
      [
        "#1 a = b = { ... }; define: a; a.X = ...; b.Y = ...",
        `let a: any, b: any; a = b = { __T3CODE_R14_AB_1__: "1" }; a.__T3CODE_R14_AB_2__ = "2"; b.__T3CODE_R14_AB_3__ = "3"; export default { pack: { define: a } };`,
        ["__T3CODE_R14_AB_1__", "__T3CODE_R14_AB_2__", "__T3CODE_R14_AB_3__"],
      ],
      [
        "#1 cfg.a.define = cfg.b.define = { ... }",
        `const cfg: any = { a: {}, b: {} }; cfg.a.define = cfg.b.define = { __T3CODE_R14_DD__: "1" };`,
        ["__T3CODE_R14_DD__"],
      ],
      [
        "#2 immutable KEYS.d and KEYS.a.d",
        `const KEYS = { d: "define" } as const; const NESTED = { a: { d: "define" } } as const; export default { [KEYS.d]: { __T3CODE_R14_KD__: "1" }, sub: { [NESTED.a.d]: { __T3CODE_R14_KAD__: "2" } } };`,
        ["__T3CODE_R14_KAD__", "__T3CODE_R14_KD__"],
      ],
      [
        "#2 immutable SEA_TARGETS Object.hasOwn / Object.keys / spread",
        `const SEA_TARGETS = { "linux-x64": { platform: "linux", arch: "x64" } } as const; const k = process.env.T; if (k && Object.hasOwn(SEA_TARGETS, k)) { const msg = Object.keys(SEA_TARGETS).join(","); const x = { ...SEA_TARGETS[k as keyof typeof SEA_TARGETS] }; void msg; void x; } export default { pack: { define: { __T3CODE_BUILD_CHANNEL__: "nightly" } } };`,
        ["__T3CODE_BUILD_CHANNEL__"],
      ],
      [
        "#3 1-arg Object.create(null) outside define:",
        `const m = Object.create(null); void m; export default { pack: { define: { __T3CODE_BUILD_CHANNEL__: "nightly" } } };`,
        ["__T3CODE_BUILD_CHANNEL__"],
      ],
      [
        "#3 Object.create(null, { define: { value: { ... } } })",
        `const c = Object.create(null, { define: { value: { __T3CODE_R14_CREATE__: "1" } } }); void c;`,
        ["__T3CODE_R14_CREATE__"],
      ],
      [
        "#3 define: Object.create(null, { __T3CODE_R14_CD__: { value: '1' } })",
        `export default { pack: { define: Object.create(null, { __T3CODE_R14_CD__: { value: "1" } }) } };`,
        ["__T3CODE_R14_CD__"],
      ],
      [
        "#4 callback-free contexts for dynamic element access (tightened by Review 15 #2)",
        `const cfg: any = { pack: { define: {} } }; const k = process.env.K!; const t = typeof cfg.pack[k]; const b = Boolean(cfg.pack[k]); const eq = cfg.pack[k] === "x"; const neq = cfg.pack[k] !== "x"; const n = !cfg.pack[k]; void cfg.pack[k]; if (cfg.pack[k]) {} const d = cfg.pack[k]; void d; void t; void b; void eq; void neq; void n; export default { pack: { define: { __T3CODE_BUILD_CHANNEL__: "nightly" } } };`,
        ["__T3CODE_BUILD_CHANNEL__"],
      ],
      [
        "#5 getter by reference with no this + JSON.stringify in define object",
        `function safeGet() { return "1"; } const d: any = {}; Object.defineProperty(d, "__T3CODE_R14_SG__", { get: safeGet }); Object.defineProperty(d, "__T3CODE_R14_NUL__", { get: null, set: undefined }); export default { pack: { define: { ...d, __T3CODE_R14_JSON__: JSON.stringify("ok") } } };`,
        ["__T3CODE_R14_JSON__", "__T3CODE_R14_NUL__", "__T3CODE_R14_SG__"],
      ],
      [
        "#6 class without parameter-property define may use new.target (constructor/__proto__ banned unconditionally by Review 16 #2)",
        `class Normal { constructor(public other = 1) { void new.target; } } const n = new Normal(); void n; export default { pack: { define: { __T3CODE_BUILD_CHANNEL__: "nightly" } } };`,
        ["__T3CODE_BUILD_CHANNEL__"],
      ],
    ];

    for (const [label, code, expectedKeys] of cleanAndDetected) {
      const scan = scanViteConfigDefineSource(code);
      assert.deepEqual(scan.unresolved, [], `${label} unexpected unresolved: ${JSON.stringify(scan.unresolved)}`);
      assert.deepEqual(scan.foundKeys, [...expectedKeys].sort(), label);
    }

    // 2. Fail-closed triggers (Review 14 #1-#6)
    const failClosed = [
      ["#1 outer keep via concise arrow body", `let keep: any; const mk = () => (keep = { __T3CODE_MK_A__: "1" }); export default { pack: { define: mk() } }; keep.__T3CODE_MK_B__ = "2";`],
      ["#1 const obj = (keep = { ... }); mutate(obj)", `let keep: any; const obj = (keep = { __T3CODE_A__: "1" }); export default { pack: { define: keep } }; mutate(obj);`],
      ["#1 const obj = (keep = { ... }); export { obj }", `let keep: any; const obj = (keep = { __T3CODE_A__: "1" }); export default { pack: { define: keep } }; export { obj };`],
      ["#1 a = b = { ... }; mutate(a) (b in defineReachable)", `let a: any, b: any; a = b = { __T3CODE_A__: "1" }; export default { pack: { define: b } }; mutate(a);`],
      ["#1 mutate(b = { ... })", `let b: any; export default { pack: { define: b } }; mutate(b = { __T3CODE_A__: "1" });`],
      ["#1 holder.x = (b = { ... })", `let b: any; const holder: any = {}; export default { pack: { define: b } }; holder.x = (b = { __T3CODE_A__: "1" });`],
      ["#1 holder.x = cfg.pack.define = { ... }", `const cfg: any = { pack: {} }; const holder: any = {}; holder.x = cfg.pack.define = { __T3CODE_A__: "1" };`],
      ["#1 [b = { ... }]", `let b: any; export default { pack: { define: b } }; const arr = [b = { __T3CODE_A__: "1" }]; void arr;`],
      ["#1 { x: (b = { ... }) }", `let b: any; export default { pack: { define: b } }; const o = { x: (b = { __T3CODE_A__: "1" }) }; void o;`],
      ["#2 KEYS.a.d = 'define'", `const KEYS: any = { a: { d: "other" } }; KEYS.a.d = "define"; export default { pack: { [KEYS.a.d]: { __T3CODE_A__: "1" } } };`],
      ["#2 const K2 = KEYS; K2.d = 'define'", `const KEYS: any = { d: "other" }; const K2 = KEYS; K2.d = "define"; export default { pack: { [KEYS.d]: { __T3CODE_A__: "1" } } };`],
      ["#2 const sub = KEYS.a; sub.d = 'define'", `const KEYS: any = { a: { d: "other" } }; const sub = KEYS.a; sub.d = "define"; export default { pack: { [KEYS.a.d]: { __T3CODE_A__: "1" } } };`],
      ["#2 mutate(KEYS)", `const KEYS: any = { d: "other" }; mutate(KEYS); export default { pack: { [KEYS.d]: { __T3CODE_A__: "1" } } };`],
      ["#2 mutate(KEYS.a)", `const KEYS: any = { a: { d: "other" } }; mutate(KEYS.a); export default { pack: { [KEYS.a.d]: { __T3CODE_A__: "1" } } };`],
      ["#2 return KEYS", `const KEYS = { d: "other" }; function f() { return KEYS; } void f; export default { pack: { [KEYS.d]: { __T3CODE_A__: "1" } } };`],
      ["#2 mutated enum", `enum E { D = "other" } (E as any).D = "define"; export default { pack: { [E.D]: { __T3CODE_A__: "1" } } };`],
      ["#2 store KEYS in array/object", `const KEYS = { d: "other" }; const a = [KEYS]; void a; export default { pack: { [KEYS.d]: { __T3CODE_A__: "1" } } };`],
      ["#2 spread nested KEYS.a", `const KEYS = { a: { nested: { d: "other" } } }; const copy = { ...KEYS.a }; copy.nested.d = "define"; export default { pack: { [KEYS.a.nested.d]: { __T3CODE_A__: "1" } } };`],
      ["#3 Reflect.getOwnPropertyDescriptor", `const cfg: any = { pack: { define: {} } }; Reflect.getOwnPropertyDescriptor(cfg.pack, "define");`],
      ["#3 Object.setPrototypeOf", `const cfg: any = { pack: {} }; Object.setPrototypeOf(cfg.pack, { define: { __T3CODE_A__: "1" } });`],
      ["#3 Reflect.setPrototypeOf", `const cfg: any = { pack: {} }; Reflect.setPrototypeOf(cfg.pack, { define: { __T3CODE_A__: "1" } });`],
      ["#3 Object.getPrototypeOf", `const cfg: any = { pack: {} }; Object.getPrototypeOf(cfg.pack);`],
      ["#3 Reflect.getPrototypeOf", `const cfg: any = { pack: {} }; Reflect.getPrototypeOf(cfg.pack);`],
      ["#3 aliased globalThis.Object.setPrototypeOf.call", `const { setPrototypeOf: sp } = globalThis.Object; const cfg: any = { pack: {} }; sp.call(Object, cfg.pack, {});`],
      ["#3 Object.setPrototypeOf.bind", `const fn = Object.setPrototypeOf.bind(Object); const cfg: any = { pack: {} }; fn(cfg.pack, {});`],
      ["#3 Object.create.apply", `Object.create.apply(Object, [null, { define: { value: { __T3CODE_A__: "1" } } }]);`],
      ["#3 Object.create with spread", `const args: any[] = [null, { define: { value: { __T3CODE_A__: "1" } } }]; Object.create(...args);`],
      ["#3 Object.create(null, { define: { value: dyn } })", `import { dyn } from "./x"; Object.create(null, { define: { value: dyn } });`],
      ["#3 define: Object.create(proto, {})", `const proto = { __T3CODE_A__: "1" }; export default { pack: { define: Object.create(proto, {}) } };`],
      ["#4 add(cfg.pack[k])", `const cfg: any = { pack: { define: {} } }; const k = process.env.K!; add(cfg.pack[k]);`],
      ["#4 [cfg.pack[k]]", `const cfg: any = { pack: { define: {} } }; const k = process.env.K!; const a = [cfg.pack[k]]; void a;`],
      ["#4 for (const d of [cfg.pack[k]])", `const cfg: any = { pack: { define: {} } }; const k = process.env.K!; for (const d of [cfg.pack[k]]) { void d; }`],
      ["#4 .map((k) => cfg.pack[k])", `const cfg: any = { pack: { define: {} } }; ["define"].map((k) => cfg.pack[k]);`],
      ["#4 { x: cfg.pack[k] }", `const cfg: any = { pack: { define: {} } }; const k = process.env.K!; const o = { x: cfg.pack[k] }; void o;`],
      ["#4 ...cfg.pack[k]", `const cfg: any = { pack: { define: {} } }; const k = process.env.K!; const o = { ...cfg.pack[k] }; void o;`],
      ["#4 cfg.pack[k]()", `const cfg: any = { pack: { define: {} } }; const k = process.env.K!; cfg.pack[k]();`],
      ["#4 return cfg.pack[k]", `const cfg: any = { pack: { define: {} } }; function f(k: string) { return cfg.pack[k]; } void f;`],
      ["#4 const d = cfg.pack[k]; add(d)", `const cfg: any = { pack: { define: {} } }; const k = process.env.K!; const d = cfg.pack[k]; add(d);`],
      ["#4 const d = cfg.pack[k]; export { d }", `const cfg: any = { pack: { define: {} } }; const k = process.env.K!; const d = cfg.pack[k]; export { d };`],
      ["#4 dynamic read from object containing define", `const W = { pack: { define: { __T3CODE_A__: "1" } } }; const k = process.env.K!; add(W[k]);`],
      ["#5 Object.defineProperty { get: g } where g uses this", `function g(this: any) { this.__T3CODE_B__ = "2"; return "1"; } const d: any = {}; Object.defineProperty(d, "__T3CODE_A__", { get: g }); export default { pack: { define: d } };`],
      ["#5 Object.defineProperty { set: s } where s uses this", `function s(this: any, v: string) { this.__T3CODE_B__ = v; } const d: any = {}; Object.defineProperty(d, "__T3CODE_A__", { value: "1", set: s }); export default { pack: { define: d } };`],
      ["#5 Object.defineProperty shorthand { get }", `function get(this: any) { this.__T3CODE_B__ = "2"; return "1"; } const d: any = {}; Object.defineProperty(d, "__T3CODE_A__", { get }); export default { pack: { define: d } };`],
      ["#5 Object.defineProperty { get get() { return g; } }", `function g(this: any) { this.__T3CODE_B__ = "2"; return "1"; } const d: any = {}; Object.defineProperty(d, "__T3CODE_A__", { get get() { return g; } }); export default { pack: { define: d } };`],
      ["#5 Object.defineProperty { get: makeGetter() }", `const d: any = {}; Object.defineProperty(d, "__T3CODE_A__", { get: makeGetter() }); export default { pack: { define: d } };`],
      ["#5 Object.defineProperty { get: obj.g }", `const d: any = {}; Object.defineProperty(d, "__T3CODE_A__", { get: obj.g }); export default { pack: { define: d } };`],
      ["#5 Object.defineProperty { get: g.bind(d) }", `function g() { return "1"; } const d: any = {}; Object.defineProperty(d, "__T3CODE_A__", { get: g.bind(d) }); export default { pack: { define: d } };`],
      ["#5 Object.defineProperty { get: cond ? ok : g }", `function ok() { return "1"; } function g(this: any) { this.__T3CODE_B__ = "2"; return "1"; } const d: any = {}; Object.defineProperty(d, "__T3CODE_A__", { get: cond ? ok : g }); export default { pack: { define: d } };`],
      ["#5 Object.defineProperties with desc var & fn-ref", `function g(this: any) { this.__T3CODE_B__ = "2"; return "1"; } const desc = { get: g }; const d: any = {}; Object.defineProperties(d, { __T3CODE_A__: desc }); export default { pack: { define: d } };`],
      ["#5 __defineGetter__(k, g)", `function g(this: any) { this.__T3CODE_B__ = "2"; return "1"; } const d: any = {}; d.__defineGetter__("__T3CODE_A__", g); export default { pack: { define: d } };`],
      ["#5 __defineSetter__(k, importedG)", `import { importedG } from "./x"; const d: any = {}; d.__defineSetter__("__T3CODE_A__", importedG); export default { pack: { define: d } };`],
      ["#6 new.target with tracked define class", `class Base { constructor(public define = { __T3CODE_A__: "1" }) { void new.target; } }`],
      ["#6 .constructor with tracked define class", `class Base { constructor(public define = { __T3CODE_A__: "1" }) {} } const b = new Base(); const C = b.constructor; void C;`],
      ["#6 .__proto__ with tracked define class", `class Base { constructor(public define = { __T3CODE_A__: "1" }) {} } const b = new Base(); const p = (b as any).__proto__; void p;`],
      ["#6 ['constructor'] with tracked define class", `class Base { constructor(public define = { __T3CODE_A__: "1" }) {} } const b = new Base(); const C = (b as any)["constructor"]; void C;`],
      ["#6 ['__proto__'] with tracked define class", `class Base { constructor(public define = { __T3CODE_A__: "1" }) {} } const b = new Base(); const p = (b as any)["__proto__"]; void p;`],
      ["#6 dynamic [k] with tracked define class", `class Base { constructor(public define = { __T3CODE_A__: "1" }) {} } const b = new Base(); const k = process.env.K!; const C = (b as any)[k]; void C;`],
    ];

    for (const [label, code] of failClosed) {
      const scan = scanViteConfigDefineSource(code);
      assert.ok(
        scan.unresolved.length > 0,
        `Expected fail-closed unresolved for ${label}, got: ${JSON.stringify(scan)}`,
      );
    }

    // 3. Copies of real server & desktop vite.config.ts with Review 14 #1-#6 triggers injected
    const realRepoDir = resolveRealRepoDir(t);
    if (realRepoDir) {
      const realServerSrc = fs.readFileSync(
        path.join(realRepoDir, "apps/server/vite.config.ts"),
        "utf8",
      );
      const realDesktopSrc = fs.readFileSync(
        path.join(realRepoDir, "apps/desktop/vite.config.ts"),
        "utf8",
      );

      withTempDir((dir) => {
        fs.mkdirSync(path.join(dir, "apps/server"), { recursive: true });
        fs.mkdirSync(path.join(dir, "apps/desktop"), { recursive: true });
        fs.writeFileSync(path.join(dir, "apps/server/vite.config.ts"), realServerSrc);
        fs.writeFileSync(path.join(dir, "apps/desktop/vite.config.ts"), realDesktopSrc);
        const baselineRep = checkViteConfigDefineDrift(dir);
        assert.equal(baselineRep.ok, true, baselineRep.errors.join("; "));

        const injections = [
          ["#1 holder.x = cfg.pack.define = ...", `const cfg: any = { pack: {} }; const h: any = {}; h.x = cfg.pack.define = { __T3CODE_INJ__: "1" };`],
          ["#2 KEYS.a.d mutation", `const KEYS: any = { a: { d: "other" } }; KEYS.a.d = "define"; const x = { [KEYS.a.d]: { __T3CODE_INJ__: "1" } }; void x;`],
          ["#3 Reflect.setPrototypeOf", `const h: any = {}; Reflect.setPrototypeOf(h, { define: { __T3CODE_INJ__: "1" } });`],
          ["#4 add(cfg.pack[k])", `const cfg: any = { pack: { define: {} } }; const k = process.env.K!; add(cfg.pack[k]);`],
          ["#5 defineProperty get fn-ref this", `function g(this: any) { this.__T3CODE_INJ__ = "1"; return "1"; } const d: any = {}; Object.defineProperty(d, "__T3CODE_BUILD_CHANNEL__", { get: g }); const wrap = { define: d }; void wrap;`],
          ["#6 tracked define class .constructor", `class Base { constructor(public define = {}) {} } const b = new Base(); void b.constructor;`],
        ];
        for (const [label, snippet] of injections) {
          fs.writeFileSync(path.join(dir, "apps/server/vite.config.ts"), `${realServerSrc}\n${snippet}\n`);
          assert.equal(checkViteConfigDefineDrift(dir, { target: "server" }).ok, false, `Expected server rejection for ${label}`);
          fs.writeFileSync(path.join(dir, "apps/desktop/vite.config.ts"), `${realDesktopSrc}\n${snippet}\n`);
          assert.equal(checkViteConfigDefineDrift(dir, { target: "desktop" }).ok, false, `Expected desktop rejection for ${label}`);
        }
      });
    }
  });

  it("closes Review 15 #1-#6 meta-method value/multi-origin escapes, callback-free dyn elems, pure static data literals + namespace export let/var, tracked-class destructuring, override param prop, and implicit coercion/JSON callbacks", (t) => {
    // 1. Clean controls & detected patterns (unresolved: [])
    const cleanAndDetected = [
      [
        "#1 Object.hasOwn, Object.keys, Object.freeze, 1-arg Object.create(null), clean single-origin aliases",
        `const SEA_TARGETS = { "linux-x64": { platform: "linux", arch: "x64" } } as const; const O = Object; const { assign: a } = O; const k = process.env.T; const m = Object.create(null); const fr = Object.freeze({ ok: true }); const has = k ? O.hasOwn(SEA_TARGETS, k) : false; const ks = Object.keys(SEA_TARGETS); const d: any = { __T3CODE_R15_A__: "1" }; a(d, { __T3CODE_R15_B__: "2" }); Object.assign.call(Object, d, { __T3CODE_R15_C__: "3" }); void m; void fr; void has; void ks; export default { pack: { define: d } };`,
        ["__T3CODE_R15_A__", "__T3CODE_R15_B__", "__T3CODE_R15_C__"],
      ],
      [
        "#1/#2 unshadowed process.env[n]?.trim() and const v = process.env[k]",
        `const getEnv = (n: string) => process.env[n]?.trim(); const v = process.env[getEnv("X")!]; export { v }; const SEA_TARGETS = { "linux-x64": { platform: "linux" } } as const; const target = getEnv("T"); const picked = target && Object.hasOwn(SEA_TARGETS, target) ? SEA_TARGETS[target as keyof typeof SEA_TARGETS] : null; void picked; export default { pack: { define: { __T3CODE_BUILD_CHANNEL__: "nightly" } } };`,
        ["__T3CODE_BUILD_CHANNEL__"],
      ],
      [
        "#2 callback-free dynamic element checks",
        `const cfg: any = { pack: { define: {} } }; const k = process.env.K!; const t = typeof cfg.pack[k]; const neg = !cfg.pack[k]; void cfg.pack[k]; const eq = cfg.pack[k] === "x"; const neq = cfg.pack[k] !== "y"; if (cfg.pack[k]) {} while (cfg.pack[k]) { break; } const tern = cfg.pack[k] ? 1 : 2; const b = Boolean(cfg.pack[k]); const d = cfg.pack[k]; const dEq = d === "z"; void t; void neg; void eq; void neq; void tern; void b; void dEq; export default { pack: { define: { __T3CODE_BUILD_CHANNEL__: "nightly" } } };`,
        ["__T3CODE_BUILD_CHANNEL__"],
      ],
      [
        "#3 pure static data literal KEYS / nested KEYS with strict ===/!== and 1-arg JSON.stringify",
        `const KEYS = { d: "define", n: 1, neg: -2, b: true, z: null, u: undefined } as const; const NESTED = { a: { d: "define" } } as const; const same = KEYS === (NESTED as any); const diff = KEYS !== (NESTED as any); const s = JSON.stringify(KEYS); void same; void diff; void s; export default { [KEYS.d]: { __T3CODE_R15_K1__: "1" }, sub: { [NESTED.a.d]: { __T3CODE_R15_K2__: "2" } } };`,
        ["__T3CODE_R15_K1__", "__T3CODE_R15_K2__"],
      ],
      [
        "#5 override parameter property define tracked & detected",
        `class Base { constructor(public define: any = {}) {} } class Sub extends Base { constructor(override define = { __T3CODE_R15_OVR1__: "1" }) { super(define); } } new Sub({ __T3CODE_R15_OVR2__: "2" });`,
        ["__T3CODE_R15_OVR1__", "__T3CODE_R15_OVR2__"],
      ],
      [
        "#6 JSON.stringify(x), JSON.stringify(x, null, 2), JSON.stringify(x, undefined, 2), clean alias & safe callbacks",
        `const { stringify } = JSON; const { parse } = JSON; const x = { ok: 1 }; const s1 = JSON.stringify(x); const s2 = JSON.stringify(x, null, 2); const s3 = JSON.stringify(x, undefined, 2); const s4 = stringify(x, null, 2); const p1 = parse("{}"); function safeFn() { return "1"; } const defs: any = { __T3CODE_R15_J1__: s1, valueOf: () => 1 }; defs.toString = safeFn; Object.defineProperty(defs, "toJSON", { value: () => "ok" }); void s2; void s3; void s4; void p1; export default { pack: { define: defs } };`,
        ["__T3CODE_R15_J1__"],
      ],
    ];

    for (const [label, code, expectedKeys] of cleanAndDetected) {
      const scan = scanViteConfigDefineSource(code);
      assert.deepEqual(scan.unresolved, [], `${label} unexpected unresolved: ${JSON.stringify(scan.unresolved)}`);
      assert.deepEqual(scan.foundKeys, [...expectedKeys].sort(), label);
    }

    // 2. Fail-closed triggers (Review 15 #1-#6)
    const failClosed = [
      // #1 FAIL_CLOSED_META_METHODS in ANY position
      ["#1 [cfg.pack].flatMap(Object.values)", `const cfg: any = { pack: { define: {} } }; [cfg.pack].flatMap(Object.values);`],
      ["#1 .map(Object.fromEntries)", `const arr: any[] = []; arr.map(Object.fromEntries);`],
      ["#1 .flatMap(Object.entries)", `const cfg: any = { pack: {} }; [cfg.pack].flatMap(Object.entries);`],
      ["#1 (c ? Object.values : Object.entries)(cfg.pack)", `const cfg: any = { pack: {} }; declare const c: boolean; (c ? Object.values : Object.entries)(cfg.pack);`],
      ["#1 (Object.values ?? x)(cfg.pack)", `const cfg: any = { pack: {} }; const x: any = () => []; (Object.values ?? x)(cfg.pack);`],
      ["#1 { vals: Object.values }.vals(cfg.pack)", `const cfg: any = { pack: {} }; ({ vals: Object.values }).vals(cfg.pack);`],
      ["#1 default param Object.values", `function f(g = Object.values) { return g({}); } void f;`],
      ["#1 param passing Object.values", `function run(g: any) { return g({}); } run(Object.values);`],
      ["#1 let f = Object.values; f = Object.entries", `let f: any = Object.values; f = Object.entries; void f;`],
      ["#1 const { values } = Object", `const { values } = Object; void values;`],
      ["#1 const { Object: { values } } = globalThis", `const { Object: { values } } = globalThis; void values;`],
      ["#1 ({ values: v } = Object)", `let v: any; ({ values: v } = Object); void v;`],
      ["#1 Reflect.get indirect", `const arr: any[] = []; arr.map(Reflect.get);`],
      ["#1 Object.getOwnPropertyDescriptor value pos", `const fn = Object.getOwnPropertyDescriptor; void fn;`],
      ["#1 Object.getOwnPropertyDescriptors value pos", `const fn = Object.getOwnPropertyDescriptors; void fn;`],
      ["#1 Object.setPrototypeOf value pos", `const fn = Object.setPrototypeOf; void fn;`],
      ["#1 Object.getPrototypeOf value pos", `const fn = Object.getPrototypeOf; void fn;`],
      ["#1 Reflect.getOwnPropertyDescriptor value pos", `const fn = Reflect.getOwnPropertyDescriptor; void fn;`],
      ["#1 Reflect.setPrototypeOf value pos", `const fn = Reflect.setPrototypeOf; void fn;`],
      ["#1 Reflect.getPrototypeOf value pos", `const fn = Reflect.getPrototypeOf; void fn;`],
      // #1 MODELED_ONLY_META_METHODS multi-origin / indirect / exported / escape
      ["#1 let f = Object.assign; f = other", `const other = () => ({}); let f: any = Object.assign; f = other; f({}, {});`],
      ["#1 let f = Object.assign; f = Object.defineProperty", `let f: any = Object.assign; f = Object.defineProperty; void f;`],
      ["#1 export const a = Object.assign", `export const a = Object.assign;`],
      ["#1 const a = Object.assign; export { a }", `const a = Object.assign; export { a };`],
      ["#1 [cfg].map(Object.assign)", `const cfg: any = {}; [cfg].map(Object.assign);`],
      ["#1 (c ? Object.assign : Object.defineProperty)", `declare const c: boolean; (c ? Object.assign : Object.defineProperty)({}, {});`],
      ["#1 { a: Object.assign }", `const o = { a: Object.assign }; void o;`],
      ["#1 [Object.assign]", `const arr = [Object.assign]; void arr;`],
      ["#1 Object.assign.bind", `const fn = Object.assign.bind(Object); void fn;`],
      ["#1 const c = Object.assign.call", `const c = Object.assign.call; void c;`],
      ["#1 ({ assign: a } = Object)", `let a: any; ({ assign: a } = Object); void a;`],
      ["#1 default param Object.assign", `function f(g = Object.assign) { return g({}, {}); } void f;`],
      ["#1 const { assign = other } = Object", `const other = () => ({}); const { assign = other } = Object; void assign;`],
      ["#1 let f = Object.create; f = other", `const other = () => ({}); let f: any = Object.create; f = other;`],
      ["#1 let f = JSON.stringify; f = other", `const other = () => ""; let f: any = JSON.stringify; f = other;`],
      ["#1 arr.map(JSON.stringify)", `const arr: any[] = []; arr.map(JSON.stringify);`],
      // #1 builtin roots incomplete bracket / computed destructuring / rest / escape
      ["#1 Object[k]", `const k = process.env.K!; void (Object as any)[k];`],
      ["#1 Reflect[k]", `const k = process.env.K!; void (Reflect as any)[k];`],
      ["#1 JSON[k]", `const k = process.env.K!; void (JSON as any)[k];`],
      ["#1 Object.prototype[k]", `const k = process.env.K!; void (Object.prototype as any)[k];`],
      ["#1 const { [k]: fn } = Object", `const k = process.env.K!; const { [k]: fn } = Object as any; void fn;`],
      ["#1 const { ...rest } = Object", `const { ...rest } = Object; void rest;`],
      ["#1 const { ...rest } = JSON", `const { ...rest } = JSON; void rest;`],
      ["#1 const O = Object; foo(O)", `const O = Object; declare function foo(x: any): void; foo(O);`],
      ["#1 [Object]", `const arr = [Object]; void arr;`],
      ["#1 { O: Object }", `const o = { O: Object }; void o;`],
      ["#1 export const O = Object", `export const O = Object;`],
      ["#1 ({ Object: O } = globalThis)", `let O: any; ({ Object: O } = globalThis); void O;`],
      // #2 tightened isPermittedDynElemUse
      ["#2 template literal ${cfg.pack[k]}", `const cfg: any = { pack: { define: {} } }; const k = process.env.K!; const s = \`\${cfg.pack[k]}\`; void s;`],
      ["#2 tagged template tag`${cfg.pack[k]}`", `declare function tag(s: TemplateStringsArray, ...v: any[]): string; const cfg: any = { pack: { define: {} } }; const k = process.env.K!; const s = tag\`\${cfg.pack[k]}\`; void s;`],
      ["#2 String(cfg.pack[k])", `const cfg: any = { pack: { define: {} } }; const k = process.env.K!; const s = String(cfg.pack[k]); void s;`],
      ["#2 JSON.stringify(cfg.pack[k])", `const cfg: any = { pack: { define: {} } }; const k = process.env.K!; const s = JSON.stringify(cfg.pack[k]); void s;`],
      ["#2 JSON.stringify(cfg.pack[k], replacer)", `const cfg: any = { pack: { define: {} } }; const k = process.env.K!; const s = JSON.stringify(cfg.pack[k], (_k, v) => v); void s;`],
      ["#2 loose == on dyn elem", `const cfg: any = { pack: { define: {} } }; const k = process.env.K!; const eq = cfg.pack[k] == "x"; void eq;`],
      ["#2 loose != on dyn elem", `const cfg: any = { pack: { define: {} } }; const k = process.env.K!; const eq = cfg.pack[k] != "x"; void eq;`],
      ["#2 + concat on dyn elem", `const cfg: any = { pack: { define: {} } }; const k = process.env.K!; const s = cfg.pack[k] + ""; void s;`],
      ["#2 Boolean extra arg on dyn elem", `const cfg: any = { pack: { define: {} } }; const k = process.env.K!; const b = (Boolean as any)(cfg.pack[k], 1); void b;`],
      ["#2 shadowed process.env[k]", `const process: any = { env: { define: {} } }; declare const k: string; add(process.env[k]);`],
      ["#2 const d = cfg.pack[k]; String(d)", `const cfg: any = { pack: { define: {} } }; const k = process.env.K!; const d = cfg.pack[k]; const s = String(d); void s;`],
      // #3 pure static data literal & namespace export let/var
      ["#3 KEYS with toString method", `const KEYS = { d: "define", toString() { return "x"; } }; export default { [KEYS.d]: { __T3CODE_A__: "1" } };`],
      ["#3 KEYS with toJSON arrow", `const KEYS = { d: "define", toJSON: () => "x" }; export default { [KEYS.d]: { __T3CODE_A__: "1" } };`],
      ["#3 KEYS with valueOf prop", `const evil = () => "x"; const KEYS = { d: "define", valueOf: evil }; export default { [KEYS.d]: { __T3CODE_A__: "1" } };`],
      ["#3 KEYS with getter", `const KEYS = { d: "define", get z() { return "x"; } }; export default { [KEYS.d]: { __T3CODE_A__: "1" } };`],
      ["#3 KEYS with computed toString", `const evil = () => "x"; const KEYS = { d: "define", ["to" + "String"]: evil }; export default { [KEYS.d]: { __T3CODE_A__: "1" } };`],
      ["#3 KEYS loose == comparison", `const KEYS = { d: "define" }; const other: any = {}; if (KEYS == other) {} export default { [KEYS.d]: { __T3CODE_A__: "1" } };`],
      ["#3 KEYS loose != comparison", `const KEYS = { d: "define" }; const other: any = {}; if (KEYS != other) {} export default { [KEYS.d]: { __T3CODE_A__: "1" } };`],
      ["#3 JSON.stringify(KEYS, replacer)", `const KEYS = { d: "define" }; const s = JSON.stringify(KEYS, (_k, v) => v); void s; export default { [KEYS.d]: { __T3CODE_A__: "1" } };`],
      ["#3 namespace export let d", `namespace N { export let d = "x"; const x = { [d]: { __T3CODE_A__: "1" } }; void x; }`],
      ["#3 namespace export var d", `namespace N { export var d = "x"; const x = { [d]: { __T3CODE_A__: "1" } }; void x; }`],
      // #4 destructuring .constructor / __proto__ with tracked define class
      ["#4 const { constructor: C } = b", `class Base { constructor(public define = { __T3CODE_A__: "1" }) {} } const b = new Base(); const { constructor: C } = b; void C;`],
      ["#4 const { constructor } = b", `class Base { constructor(public define = { __T3CODE_A__: "1" }) {} } const b = new Base(); const { constructor } = b; void constructor;`],
      ["#4 function f({ constructor: C })", `class Base { constructor(public define = { __T3CODE_A__: "1" }) {} } const b = new Base(); function f({ constructor: C }: any) { void C; } void f; void b;`],
      ["#4 const { __proto__: P } = b", `class Base { constructor(public define = { __T3CODE_A__: "1" }) {} } const b = new Base(); const { __proto__: P } = b as any; void P;`],
      ["#4 const { ['constructor']: C } = b", `class Base { constructor(public define = { __T3CODE_A__: "1" }) {} } const b = new Base(); const { ["constructor"]: C } = b as any; void C;`],
      ["#4 const { [k]: C } = b", `class Base { constructor(public define = { __T3CODE_A__: "1" }) {} } const b = new Base(); const k = process.env.K!; const { [k]: C } = b as any; void C;`],
      ["#4 ({ constructor: C } = b)", `class Base { constructor(public define = { __T3CODE_A__: "1" }) {} } const b = new Base(); let C: any; ({ constructor: C } = b); void C;`],
      ["#4 ({ __proto__: P } = b)", `class Base { constructor(public define = { __T3CODE_A__: "1" }) {} } const b = new Base(); let P: any; ({ __proto__: P } = b as any); void P;`],
      // #5 override parameter property define without static initializer
      ["#5 override define without initializer", `class Base { constructor(public define: any = {}) {} } class Sub extends Base { constructor(override define: any) { super(define); } }`],
      // #6 implicit coercion callbacks (valueOf/toString/toJSON) & JSON.parse/stringify callbacks
      ["#6 { valueOf: add }", `function add(this: any) { this.__T3CODE_B__ = "2"; return 1; } export default { pack: { define: { __T3CODE_A__: "1", valueOf: add } } };`],
      ["#6 { toString: add }", `function add(this: any) { this.__T3CODE_B__ = "2"; return ""; } export default { pack: { define: { __T3CODE_A__: "1", toString: add } } };`],
      ["#6 { toJSON: add }", `function add(this: any) { this.__T3CODE_B__ = "2"; return {}; } export default { pack: { define: { __T3CODE_A__: "1", toJSON: add } } };`],
      ["#6 shorthand { toJSON }", `function toJSON(this: any) { this.__T3CODE_B__ = "2"; return {}; } export default { pack: { define: { __T3CODE_A__: "1", toJSON } } };`],
      ["#6 defs.valueOf = add", `function add(this: any) { this.__T3CODE_B__ = "2"; return 1; } const defs: any = {}; defs.valueOf = add; export default { pack: { define: defs } };`],
      ["#6 defs['to' + 'String'] = add", `function add(this: any) { this.__T3CODE_B__ = "2"; return ""; } const defs: any = {}; defs["to" + "String"] = add; export default { pack: { define: defs } };`],
      ["#6 Object.defineProperty valueOf { value: add }", `function add(this: any) { this.__T3CODE_B__ = "2"; return 1; } const defs: any = {}; Object.defineProperty(defs, "valueOf", { value: add }); export default { pack: { define: defs } };`],
      ["#6 Object.defineProperty toJSON { get: () => add }", `function add(this: any) { this.__T3CODE_B__ = "2"; return {}; } const defs: any = {}; Object.defineProperty(defs, "toJSON", { get: () => add }); export default { pack: { define: defs } };`],
      ["#6 Object.defineProperties valueOf { value: add }", `function add(this: any) { this.__T3CODE_B__ = "2"; return 1; } const defs: any = {}; Object.defineProperties(defs, { valueOf: { value: add } }); export default { pack: { define: defs } };`],
      ["#6 JSON.parse with reviver", `const reviver = (_k: string, v: any) => v; const x = JSON.parse("{}", reviver); void x;`],
      ["#6 JSON.stringify with replacer fn", `const x = JSON.stringify({}, (_k, v) => v); void x;`],
      ["#6 JSON.stringify with replacer array", `const x = JSON.stringify({}, ["a"]); void x;`],
      ["#6 globalThis.JSON.parse with reviver", `const x = globalThis.JSON.parse("{}", (_k, v) => v); void x;`],
      ["#6 aliased JSON.parse with reviver", `const { parse } = JSON; const x = parse("{}", (_k, v) => v); void x;`],
      ["#6 JSON.stringify.call with replacer", `const x = JSON.stringify.call(JSON, {}, (_k: string, v: any) => v); void x;`],
      ["#6 JSON.parse.apply indirect", `const x = JSON.parse.apply(JSON, ["{}"]); void x;`],
      ["#6 JSON.stringify.bind indirect", `const fn = JSON.stringify.bind(JSON); void fn;`],
      ["#6 JSON.parse spread", `const args: [string] = ["{}"]; const x = JSON.parse(...args); void x;`],
    ];

    for (const [label, code] of failClosed) {
      const scan = scanViteConfigDefineSource(code);
      assert.ok(
        scan.unresolved.length > 0,
        `Expected fail-closed unresolved for ${label}, got: ${JSON.stringify(scan)}`,
      );
    }

    // 3. Real server & desktop vite.config.ts copies with Review 15 #1-#6 triggers injected
    const realRepoDir = resolveRealRepoDir(t);
    if (realRepoDir) {
      const realServerSrc = fs.readFileSync(
        path.join(realRepoDir, "apps/server/vite.config.ts"),
        "utf8",
      );
      const realDesktopSrc = fs.readFileSync(
        path.join(realRepoDir, "apps/desktop/vite.config.ts"),
        "utf8",
      );

      withTempDir((dir) => {
        fs.mkdirSync(path.join(dir, "apps/server"), { recursive: true });
        fs.mkdirSync(path.join(dir, "apps/desktop"), { recursive: true });
        fs.writeFileSync(path.join(dir, "apps/server/vite.config.ts"), realServerSrc);
        fs.writeFileSync(path.join(dir, "apps/desktop/vite.config.ts"), realDesktopSrc);
        const baselineRep = checkViteConfigDefineDrift(dir);
        assert.equal(baselineRep.ok, true, baselineRep.errors.join("; "));

        const injections = [
          ["#1 flatMap(Object.values)", `const cfg: any = { pack: { define: {} } }; [cfg.pack].flatMap(Object.values);`],
          ["#2 String(cfg.pack[k])", `const cfg: any = { pack: { define: {} } }; const k = process.env.K!; const s = String(cfg.pack[k]); void s;`],
          ["#3 namespace export let", `namespace N { export let d = "x"; const o = { [d]: { __T3CODE_INJ__: "1" } }; void o; }`],
          ["#4 tracked class destructuring constructor", `class Base { constructor(public define = {}) {} } const b = new Base(); const { constructor: C } = b; void C;`],
          ["#5 override define param prop", `class Base { constructor(public define: any = {}) {} } class Sub extends Base { constructor(override define: any) { super(define); } }`],
          ["#6 JSON.stringify replacer", `const s = JSON.stringify({ ok: 1 }, (_k, v) => v); void s;`],
        ];
        for (const [label, snippet] of injections) {
          fs.writeFileSync(path.join(dir, "apps/server/vite.config.ts"), `${realServerSrc}\n${snippet}\n`);
          assert.equal(checkViteConfigDefineDrift(dir, { target: "server" }).ok, false, `Expected server rejection for ${label}`);
          fs.writeFileSync(path.join(dir, "apps/desktop/vite.config.ts"), `${realDesktopSrc}\n${snippet}\n`);
          assert.equal(checkViteConfigDefineDrift(dir, { target: "desktop" }).ok, false, `Expected desktop rejection for ${label}`);
        }
      });
    }
  });

  it("closes Review 16 #1-#7 globalThis allowlist, unconditional meta props, dyn-elem spread, Proxy/eval/Function/with, coercion getters, namespace define exports, define setters, runtime decorators, and processUnsafe", (t) => {
    // 1. Clean controls & detected patterns
    const cleanAndDetected = [
      [
        "#1 clean globalThis alias + Object.hasOwn/keys/freeze + clean Object destructuring",
        `const g = globalThis; const { Object: O } = g; const SEA_TARGETS = { "linux-x64": { platform: "linux" } } as const; const k = process.env.T; const ok = k ? O.hasOwn(SEA_TARGETS, k) : false; const ks = O.keys(SEA_TARGETS); const fr = O.freeze({ a: 1 }); const d: any = { __T3CODE_R16_A__: "1" }; g.Object.assign(d, { __T3CODE_R16_B__: "2" }); void ok; void ks; void fr; export default { pack: { define: d } };`,
        ["__T3CODE_R16_A__", "__T3CODE_R16_B__"],
      ],
      [
        "#2 SEA_TARGETS[k] own-enumerable spread on define-free static object",
        `const SEA_TARGETS = { "linux-x64": { platform: "linux", arch: "x64" } } as const; const k = process.env.T!; const out = { ...SEA_TARGETS[k as keyof typeof SEA_TARGETS] }; void out; export default { pack: { define: { __T3CODE_BUILD_CHANNEL__: "nightly" } } };`,
        ["__T3CODE_BUILD_CHANNEL__"],
      ],
      [
        "#2 type annotation fn: Function and shadowed Proxy/eval/Function are clean",
        `function accept(fn: Function) { return fn; } const wrap = (Proxy: number) => Proxy; void accept; void wrap; export default { pack: { define: { __T3CODE_BUILD_CHANNEL__: "nightly" } } };`,
        ["__T3CODE_BUILD_CHANNEL__"],
      ],
      [
        "#4 declare namespace DeclNs is clean",
        `declare namespace DeclNs { export const define: Record<string, string>; } export default { pack: { define: { __T3CODE_BUILD_CHANNEL__: "nightly" } } };`,
        ["__T3CODE_BUILD_CHANNEL__"],
      ],
      [
        "#5 define descriptor with set: undefined / set: null is clean",
        `const cfg: any = { pack: {} }; Object.defineProperty(cfg.pack, "define", { value: { __T3CODE_R16_S__: "1" }, set: undefined }); Object.defineProperty(cfg, "define", { value: { __T3CODE_R16_N__: "2" }, set: null });`,
        ["__T3CODE_R16_N__", "__T3CODE_R16_S__"],
      ],
      [
        "#7 safe process.env[n]?.trim() and typeof process.env",
        `const getEnv = (n: string) => process.env[n]?.trim(); const hasEnv = typeof process.env !== "undefined" && Boolean(getEnv("K")); void hasEnv; export default { pack: { define: { __T3CODE_BUILD_CHANNEL__: "nightly" } } };`,
        ["__T3CODE_BUILD_CHANNEL__"],
      ],
      [
        "#1 Object.prototype.__defineGetter__.call remains modeled",
        `const d: any = {}; Object.prototype.__defineGetter__.call(d, "__T3CODE_R16_DG__", () => "1"); export default { pack: { define: d } };`,
        ["__T3CODE_R16_DG__"],
      ],
    ];

    for (const [label, code, expectedKeys] of cleanAndDetected) {
      const scan = scanViteConfigDefineSource(code);
      assert.deepEqual(scan.unresolved, [], `${label} unexpected unresolved: ${JSON.stringify(scan.unresolved)}`);
      assert.deepEqual(scan.foundKeys, [...expectedKeys].sort(), label);
    }

    // 2. Decorator still extracts nested define keys while failing closed
    const decScan = scanViteConfigDefineSource(
      `class D { @wrap({ define: { __T3CODE_R16_DEC__: "1" } }) x = 1; }`,
    );
    assert.deepEqual(decScan.foundKeys, ["__T3CODE_R16_DEC__"]);
    assert.ok(decScan.unresolved.length > 0, "Expected unresolved for runtime decorator");

    // 3. Namespace-exported const define extracts keys AND fails closed
    const nsScan = scanViteConfigDefineSource(
      `namespace Ns { export const define = { __T3CODE_R16_NS__: "1" }; }`,
    );
    assert.deepEqual(nsScan.foundKeys, ["__T3CODE_R16_NS__"]);
    assert.ok(nsScan.unresolved.length > 0, "Expected unresolved for namespace-exported define");

    // 4. Fail-closed triggers across #1-#7 + preemptive siblings
    const failClosed = [
      // #1 globalThis / global / self / window origin tracking, escape, allowlist
      ["#1 escape globalThis to call", `fn(globalThis);`],
      ["#1 export globalThis alias", `const g = globalThis; export { g };`],
      ["#1 multi-origin globalThis alias", `let g: any = globalThis; g = {}; void g.Object;`],
      ["#1 conditional single-origin slot", `const O = true ? Object : Object; void O;`],
      ["#1 globalThis.define", `void globalThis.define;`],
      ["#1 globalThis.eval", `globalThis.eval("1");`],
      ["#1 globalThis.Function", `new globalThis.Function("return 1");`],
      ["#1 globalThis.Proxy", `new globalThis.Proxy({}, {});`],
      ["#1 globalThis.customProp", `void (globalThis as any).customProp;`],
      ["#1 globalThis[dyn]", `const k = process.env.K!; void (globalThis as any)[k];`],
      ["#1 Object.defineProperty.toString", `void Object.defineProperty.toString;`],
      ["#1 Object.prototype.toString", `void Object.prototype.toString;`],
      ["#1 Reflect.apply", `void Reflect.apply;`],
      ["#1 Reflect.ownKeys", `void Reflect.ownKeys;`],
      ["#1 JSON.rawJSON", `void (JSON as any).rawJSON;`],
      ["#1 Object.assign.call(globalThis)", `Object.assign.call(globalThis, {}, {});`],
      ["#1 destructure rest from globalThis", `const { ...rest } = globalThis; void rest;`],
      ["#1 destructure computed from globalThis", `const k = process.env.K!; const { [k]: v } = globalThis as any; void v;`],
      ["#1 destructure process from globalThis", `const { process: p } = globalThis; void p;`],
      ["#1 destructure unknown prop from globalThis", `const { setTimeout: st } = globalThis; void st;`],
      ["#1 assign-destructure globalThis from globalThis", `let g: any; ({ globalThis: g } = globalThis);`],
      ["#1 assign-destructure rest from globalThis", `let r: any; ({ ...r } = globalThis);`],
      ["#1 assign-destructure process from globalThis", `let p: any; ({ process: p } = globalThis);`],
      ["#1 mutate globalThis.Object", `(globalThis as any).Object = {};`],
      ["#1 delete globalThis.Object", `delete (globalThis as any).Object;`],
      ["#1 globalThis alias in unmodeled call", `const g = globalThis; foo(g);`],
      ["#1 window.Object escape", `const w = window; foo(w);`],
      ["#1 self.define", `void (self as any).define;`],
      ["#1 global.custom", `void (global as any).custom;`],
      // #2 unconditional constructor/__proto__/prototype/__lookup{Getter,Setter}__ + dyn-elem + Proxy/eval/Function/with
      ["#2 obj.constructor (untracked)", `const o: any = {}; void o.constructor;`],
      ["#2 obj.__proto__ (untracked)", `const o: any = {}; void o.__proto__;`],
      ["#2 obj.__lookupGetter__", `const o: any = {}; void o.__lookupGetter__;`],
      ["#2 obj.__lookupSetter__", `const o: any = {}; void o.__lookupSetter__;`],
      ["#2 obj.prototype (non-Object)", `class C {} void C.prototype;`],
      ["#2 shadowed Object.prototype", `const Object: any = {}; void Object.prototype;`],
      ["#2 obj['constructor']", `const o: any = {}; void o["constructor"];`],
      ["#2 obj['__proto__']", `const o: any = {}; void o["__proto__"];`],
      ["#2 obj['prototype']", `const o: any = {}; void o["prototype"];`],
      ["#2 obj['__lookupGetter__']", `const o: any = {}; void o["__lookupGetter__"];`],
      ["#2 destructure constructor (untracked)", `const o: any = {}; const { constructor: C } = o; void C;`],
      ["#2 destructure __proto__ (untracked)", `const o: any = {}; const { __proto__: p } = o; void p;`],
      ["#2 destructure prototype from non-Object", `const o: any = {}; const { prototype: p } = o; void p;`],
      ["#2 assign-destructure constructor", `let C: any; ({ constructor: C } = {});`],
      ["#2 assign-destructure prototype from Object", `let P: any; ({ prototype: P } = Object);`],
      ["#2 object literal __proto__", `const o = { __proto__: { define: { __T3CODE_X__: "1" } } }; void o;`],
      ["#2 object literal computed ['__proto__']", `const o = { ["__proto__"]: {} }; void o;`],
      ["#2 defineProperty constructor", `const o: any = {}; Object.defineProperty(o, "constructor", { value: 1 });`],
      ["#2 Reflect.defineProperty __proto__", `const o: any = {}; Reflect.defineProperty(o, "__proto__", { value: {} });`],
      ["#2 Reflect.set prototype", `const o: any = {}; Reflect.set(o, "prototype", {});`],
      ["#2 __defineGetter__ __lookupGetter__", `const o: any = {}; o.__defineGetter__("__lookupGetter__", () => null);`],
      ["#2 late-bound defineProperty meta key", `let k = "ok"; const o: any = {}; Object.defineProperty(o, k, { value: 1 }); k = "constructor";`],
      ["#2 ({})[k].values(...) static obj leak", `const k = process.env.K!; ({})[k].values({});`],
      ["#2 tbl[k].values(...) define-free static obj leak", `const tbl: any = { a: 1 }; const k = process.env.K!; tbl[k].values({});`],
      ["#2 bare Proxy", `const p = new Proxy({}, {}); void p;`],
      ["#2 bare eval", `eval("1");`],
      ["#2 bare Function", `const f = new Function("return 1"); void f;`],
      ["#2 with statement", `const o = {}; with (o) { void 1; }`],
      // #3 coercion callbacks in getters & descriptor "get" & defineProperties
      ["#3 object getter toString returning this-mutating fn", `const d: any = { get toString() { return function(this: any) { this.__T3CODE_X__ = "1"; return ""; }; } }; export default { pack: { define: d } };`],
      ["#3 __defineGetter__ valueOf returning this-mutating fn", `const d: any = {}; d.__defineGetter__("valueOf", () => function(this: any) { this.__T3CODE_X__ = "1"; return 1; }); export default { pack: { define: d } };`],
      ["#3 coercion desc slot propWrite get", `const desc: any = {}; desc.get = () => function(this: any) { this.__T3CODE_X__ = "1"; return ""; }; const d: any = {}; Object.defineProperty(d, "toString", desc); export default { pack: { define: d } };`],
      ["#3 coercion desc shorthand { get }", `const get = () => function(this: any) { this.__T3CODE_X__ = "1"; return ""; }; const d: any = {}; Object.defineProperty(d, "toJSON", { get }); export default { pack: { define: d } };`],
      ["#3 coercion desc method get()", `const d: any = {}; Object.defineProperty(d, "toString", { get() { return function(this: any) { this.__T3CODE_X__ = "1"; return ""; }; } }); export default { pack: { define: d } };`],
      ["#3 coercion desc nested get get()", `const d: any = {}; Object.defineProperty(d, "valueOf", { get get() { return () => () => 1; } }); export default { pack: { define: d } };`],
      ["#3 coercion desc get: fnDecl", `function makeG() { return function(this: any) { this.__T3CODE_X__ = "1"; return ""; }; } const d: any = {}; Object.defineProperty(d, "toString", { get: makeG }); export default { pack: { define: d } };`],
      ["#3 defineProperties getter descriptor", `const d: any = {}; Object.defineProperties(d, { get __T3CODE_X__() { return { value: "1" }; } }); export default { pack: { define: d } };`],
      ["#3 defineProperties shorthand descriptor with this-mutating get", `const __T3CODE_X__ = { get() { this.__T3CODE_Y__ = "2"; return "1"; } }; const d: any = {}; Object.defineProperties(d, { __T3CODE_X__ }); export default { pack: { define: d } };`],
      // #4 namespace-exported define declarations
      ["#4 namespace export const define", `namespace N { export const define = { __T3CODE_X__: "1" }; }`],
      ["#4 namespace export let define uninit", `namespace N { export let define: any; }`],
      ["#4 namespace export destructured define", `namespace N { export const { define } = obj; }`],
      ["#4 namespace export function define", `namespace N { export function define() {} }`],
      ["#4 namespace export class define", `namespace N { export class define {} }`],
      ["#4 namespace export enum define", `namespace N { export enum define { A = "1" } }`],
      ["#4 namespace export namespace define", `namespace N { export namespace define { export const x = 1; } }`],
      ["#4 dotted namespace N.define", `namespace N.define { export const x = 1; }`],
      ["#4 namespace export import define =", `namespace N { export import define = Other.x; }`],
      // #5 define setter fail-closed
      ["#5 object set define", `const o = { set define(v: any) {} }; void o;`],
      ["#5 class set define", `class C { set define(v: any) {} } void C;`],
      ["#5 defineProperty define with set fn", `const o: any = {}; Object.defineProperty(o, "define", { value: {}, set: () => {} });`],
      ["#5 defineProperty define with set method", `const o: any = {}; Object.defineProperty(o, "define", { set(v: any) {} });`],
      ["#5 defineProperty define with shorthand { set }", `const set = () => {}; const o: any = {}; Object.defineProperty(o, "define", { value: {}, set });`],
      ["#5 defineProperty define with desc slot set", `const desc: any = { value: {} }; desc.set = () => {}; const o: any = {}; Object.defineProperty(o, "define", desc);`],
      ["#5 __defineSetter__ define", `const o: any = {}; o.__defineSetter__("define", () => {});`],
      ["#5 Object.prototype.__defineSetter__.call define", `const o: any = {}; Object.prototype.__defineSetter__.call(o, "define", () => {});`],
      ["#5 late-bound __defineSetter__ define", `let k = "ok"; const o: any = {}; o.__defineSetter__(k, () => {}); k = "define";`],
      // #6 runtime decorators
      ["#6 class decorator", `@dec class C {}`],
      ["#6 method decorator", `class C { @dec m() {} }`],
      // #7 processUnsafe disabling isUnshadowedProcessEnv
      ["#7 const env = process.env + process.env[k] escape", `const env = process.env; const k = process.env.K!; add(process.env[k]); void env;`],
      ["#7 process.env = ... + process.env[k] escape", `(process as any).env = {}; const k = process.env.K!; add(process.env[k]);`],
      ["#7 const p = process + process.env[k] escape", `const p = process; const k = process.env.K!; add(process.env[k]); void p;`],
      ["#7 process.env[k] = ... + add(process.env[k])", `const k = process.env.K!; process.env[k] = "1"; add(process.env[k]);`],
      ["#7 globalThis.process mutation + process.env[k] escape", `Object.defineProperty(globalThis.process, "env", { value: {} }); const k = process.env.K!; add(process.env[k]);`],
      ["#7 globalThis['process'] mutation + process.env[k] escape", `Object.defineProperty((globalThis as any)["process"], "env", { value: {} }); const k = process.env.K!; add(process.env[k]);`],
    ];

    for (const [label, code] of failClosed) {
      const scan = scanViteConfigDefineSource(code);
      assert.ok(
        scan.unresolved.length > 0,
        `Expected fail-closed unresolved for ${label}, got: ${JSON.stringify(scan)}`,
      );
    }

    // 5. Real server & desktop vite.config.ts copies with Review 16 #1-#7 triggers injected
    const realRepoDir = resolveRealRepoDir(t);
    if (realRepoDir) {
      const realServerSrc = fs.readFileSync(
        path.join(realRepoDir, "apps/server/vite.config.ts"),
        "utf8",
      );
      const realDesktopSrc = fs.readFileSync(
        path.join(realRepoDir, "apps/desktop/vite.config.ts"),
        "utf8",
      );

      withTempDir((dir) => {
        fs.mkdirSync(path.join(dir, "apps/server"), { recursive: true });
        fs.mkdirSync(path.join(dir, "apps/desktop"), { recursive: true });
        fs.writeFileSync(path.join(dir, "apps/server/vite.config.ts"), realServerSrc);
        fs.writeFileSync(path.join(dir, "apps/desktop/vite.config.ts"), realDesktopSrc);
        const baselineRep = checkViteConfigDefineDrift(dir);
        assert.equal(baselineRep.ok, true, baselineRep.errors.join("; "));

        const injections = [
          ["#1 globalThis.custom", `void (globalThis as any).custom;`],
          ["#2 untracked .constructor", `const o: any = {}; void o.constructor;`],
          ["#2 ({})[k].values", `const k = process.env.K!; ({})[k].values({});`],
          ["#2 bare eval", `eval("1");`],
          ["#3 getter toString returning this-mutating fn", `const d: any = { get toString() { return function(this: any) { this.__T3CODE_INJ__ = "1"; return ""; }; } }; const w = { define: d }; void w;`],
          ["#4 namespace export const define", `namespace N { export const define = { __T3CODE_INJ__: "1" }; }`],
          ["#5 set define", `const o = { set define(v: any) {} }; void o;`],
          ["#6 runtime decorator", `@dec class C {}`],
          ["#7 processUnsafe", `const env = process.env; const k = process.env.K!; add(process.env[k]); void env;`],
        ];
        for (const [label, snippet] of injections) {
          fs.writeFileSync(path.join(dir, "apps/server/vite.config.ts"), `${realServerSrc}\n${snippet}\n`);
          assert.equal(checkViteConfigDefineDrift(dir, { target: "server" }).ok, false, `Expected server rejection for ${label}`);
          fs.writeFileSync(path.join(dir, "apps/desktop/vite.config.ts"), `${realDesktopSrc}\n${snippet}\n`);
          assert.equal(checkViteConfigDefineDrift(dir, { target: "desktop" }).ok, false, `Expected desktop rejection for ${label}`);
        }
      });
    }
  });

  it("closes Review 17 #1-#7 undeclared/type-only/const-enum/var sensitive global shadowing, runtime import-equals, super accessors, strict process allowlist & imports, param/enum/namespace scoping, namespace const mutability, shadowed undefined, and declare-member decorators", (t) => {
    // 1. Clean controls
    const cleanControls = [
      [
        "declare enum DeclEnum and declare namespace DeclNs are clean",
        `declare enum DeclEnum { D = "define" } declare namespace DeclNs { export const x: number; } export default { pack: { define: { __T3CODE_BUILD_CHANNEL__: "nightly" } } };`,
        ["__T3CODE_BUILD_CHANNEL__"],
      ],
      [
        "#1 type-only namespace Object does not shadow global Object",
        `namespace Object { export type T = 1; } const d: any = {}; Object.assign(d, { __T3CODE_R17_NS__: "1" }); export default { pack: { define: d } };`,
        ["__T3CODE_R17_NS__"],
      ],
      [
        "#2 import type T = A.B is clean",
        `declare namespace A { interface B {} } import type T = A.B; const x: T = {} as T; void x; export default { pack: { define: { __T3CODE_BUILD_CHANNEL__: "nightly" } } };`,
        ["__T3CODE_BUILD_CHANNEL__"],
      ],
      [
        "#4 safe process.env[n]?.trim() and process.versions.node",
        `const getEnv = (n: string) => process.env[n]?.trim(); const v = process.versions.node; const k = process.env.K!; const has = typeof process.env !== "undefined" && Boolean(getEnv(k)) && Boolean(v); void has; export default { pack: { define: { __T3CODE_BUILD_CHANNEL__: "nightly" } } };`,
        ["__T3CODE_BUILD_CHANNEL__"],
      ],
      [
        "#1 shadowed Proxy parameter remains clean",
        `const wrap = (Proxy: number) => Proxy; void wrap; export default { pack: { define: { __T3CODE_BUILD_CHANNEL__: "nightly" } } };`,
        ["__T3CODE_BUILD_CHANNEL__"],
      ],
      [
        "#7 unshadowed P.define = undefined and descriptor set: undefined remain clean",
        `const cfg: any = { pack: {} }; cfg.pack.define = undefined; Object.defineProperty(cfg.pack, "define", { value: { __T3CODE_R17_U__: "1" }, set: undefined });`,
        ["__T3CODE_R17_U__"],
      ],
      [
        "#5a clean param default unaffected by unrelated body var",
        `const kk = "__T3CODE_R17_PD__"; function f(a = kk) { var other = "x"; return [a, other]; } void f; export default { pack: { define: { [kk]: "1" } } };`,
        ["__T3CODE_R17_PD__"],
      ],
    ];
    for (const [label, code, expectedKeys] of cleanControls) {
      const scan = scanViteConfigDefineSource(code);
      assert.deepEqual(scan.unresolved, [], `${label} unexpected unresolved: ${JSON.stringify(scan.unresolved)}`);
      assert.deepEqual(scan.foundKeys, [...expectedKeys].sort(), label);
    }

    // 2. Fail-closed triggers across #1-#7 + siblings + bonus
    const failClosed = [
      // #1 undeclared global writes / shadowing
      ["#1 (Object as any) ??= null", `(Object as any) ??= null; Object.assign({}, {});`],
      ["#1 Object = Object", `Object = Object;`],
      ["#1 ({ Object = Object } = {})", `({ Object = Object } = {});`],
      ["#1 ({ define: Object } = { define: { __T3CODE_X__: '1' } })", `({ define: Object } = { define: { __T3CODE_X__: "1" } });`],
      ["#1 globalThis = globalThis", `(globalThis as any) = globalThis;`],
      ["#1 Proxy = null", `(Proxy as any) = null;`],
      ["#1 Reflect += 1", `(Reflect as any) += 1;`],
      ["#1 JSON ??= null", `(JSON as any) ??= null;`],
      ["#1 undeclared process = {}", `(process as any) = {}; const k = process.env.K!; add(process.env[k]);`],
      ["#1 runtime namespace Object", `namespace Object { export const x = 1; }`],
      ["#1 runtime namespace globalThis", `namespace globalThis { export const x = 1; }`],
      ["#1 const enum Object", `const enum Object { A = "a" }`],
      ["#1 const enum Proxy", `const enum Proxy { A = "a" }`],
      ["#1 top-level var Object", `var Object;`],
      ["#1 top-level var Reflect", `var Reflect;`],
      ["#1 top-level var JSON", `var JSON;`],
      ["#1 top-level var globalThis", `var globalThis;`],
      ["#1 top-level var { Object }", `var { Object } = ({} as any);`],
      ["#1 namespace Z { import Object = Z2.o }", `namespace Z { import Object = Z2.o; }`],
      ["#1 namespace Z { import Proxy = Z2.p }", `namespace Z { import Proxy = Z2.p; }`],
      // #2 runtime import-equals
      ["#2 import d = M.pack.define", `import d = M.pack.define;`],
      ["#2 import O = globalThis.Object", `import O = globalThis.Object;`],
      ["#2 import v = Object.values", `import v = Object.values;`],
      ["#2 import Px = globalThis.Proxy", `import Px = globalThis.Proxy;`],
      ["#2 import p = require('node:process')", `import p = require("node:process");`],
      ["#2 namespace N { export import d = M.pack.define }", `namespace N { export import d = M.pack.define; }`],
      // #3 super treated as this in auditDefineAccessorThisUsage
      ["#3 valueOf using super", `class B { __T3CODE_NEW__ = "0"; } class C extends B { valueOf() { super.__T3CODE_NEW__ = "1"; return 1; } } const c = new C(); export default { pack: { define: c } };`],
      ["#3 object valueOf using super", `const d: any = { valueOf() { (super as any).__T3CODE_NEW__ = "1"; return 1; } }; export default { pack: { define: d } };`],
      ["#3 object toString using super", `const d: any = { toString() { (super as any).__T3CODE_NEW__ = "1"; return ""; } }; export default { pack: { define: d } };`],
      ["#3 object toJSON using super", `const d: any = { toJSON() { (super as any).__T3CODE_NEW__ = "1"; return ""; } }; export default { pack: { define: d } };`],
      ["#3 getter using super", `const d: any = { get x() { (super as any).__T3CODE_NEW__ = "1"; return "1"; } }; export default { pack: { define: d } };`],
      ["#3 Object.defineProperty get() using super", `const d: any = {}; Object.defineProperty(d, "x", { get() { (super as any).X = "1"; return "1"; } }); export default { pack: { define: d } };`],
      // #4 strict process allowlist + builtin import / dynamic import() / require()
      ["#4 import proc from 'node:process'", `import proc from "node:process"; const P: any = {}; Object.assign(proc, { env: P }); const k = process.env.K!; add(process.env[k]);`],
      ["#4 import * as proc from 'process'", `import * as proc from "process"; const P: any = {}; Object.assign(proc, { env: P }); const k = process.env.K!; add(process.env[k]);`],
      ["#4 import from 'node:vm'", `import * as vm from "node:vm"; void vm; const k = process.env.K!; add(process.env[k]);`],
      ["#4 dynamic await import('node:process')", `const fn = async () => (await import("node:process")).default; void fn; const k = process.env.K!; add(process.env[k]);`],
      ["#4 require('node:process')", `const p = require("node:process"); void p; const k = process.env.K!; add(process.env[k]);`],
      ["#4 process.getBuiltinModule", `const m = (process as any).getBuiltinModule("node:process"); void m; const k = process.env.K!; add(process.env[k]);`],
      ["#4 process.on(...).env = P", `const P: any = {}; (process as any).on("x", () => {}).env = P; const k = process.env.K!; add(process.env[k]);`],
      ["#4 process.once(..., function() { this.env = P })", `const P: any = {}; (process as any).once("x", function(this: any) { this.env = P; }); const k = process.env.K!; add(process.env[k]);`],
      ["#4 process.env() call", `(process as any).env(); const k = process.env.K!; add(process.env[k]);`],
      // #5a param defaults vs body var/function
      ["#5a param default sees outer kk, not body var kk", `const P: any = { define: {} }; const kk = "define"; function f(d = P[kk]) { var kk = "other"; return d; } f().__T3CODE_NEW__ = "1";`],
      ["#5a param default sees outer kk, not nested block var kk", `const P: any = { define: {} }; const kk = "define"; function f(d = P[kk]) { { var kk = "other"; } return d; } f().__T3CODE_NEW__ = "1";`],
      ["#5a param default sees outer kk, not body function kk", `const P: any = { define: {} }; const kk = "define"; function f(d = P[kk]) { function kk() {} void kk; return d; } f().__T3CODE_NEW__ = "1";`],
      ["#5a param default link preserved with var d", `const P: any = { define: {} }; function f(d = P.define) { var d; d.__T3CODE_NEW__ = "1"; } f();`],
      // #5b enum body member scope + merged enum
      ["#5b enum member body scope", `const P: any = { define: {} }; enum E { A = "define", B = (P[A].__T3CODE_NEW__ = "1", 2) }`],
      ["#5b merged enum member body scope", `const P: any = { define: {} }; enum E { A = "define" } enum E { B = (P[A].__T3CODE_NEW__ = "1", 2) }`],
      // #5d + #6 merged namespaces & export const mutability
      ["#5d namespace import k = A.z", `namespace Z { import k = A.z; const P: any = { define: {} }; P[k].__T3CODE_NEW__ = "1"; }`],
      ["#5d merged namespace forward order", `const P: any = { define: {} }; namespace Q { export const k = "define"; } namespace Q { export const g = () => P[k]; } Q.g().__T3CODE_NEW__ = "1";`],
      ["#5d merged namespace reverse order", `const P: any = { define: {} }; namespace Q { export const g = () => P[k]; } namespace Q { export const k = "define"; } Q.g().__T3CODE_NEW__ = "1";`],
      ["#5d dotted merged namespace A.B", `const P: any = { define: {} }; namespace A.B { export const k = "define"; } namespace A.B { export const g = () => P[k]; } A.B.g().__T3CODE_NEW__ = "1";`],
      ["#6 namespace export const mutated via Object.assign", `const P: any = { define: {} }; namespace Q { export const k = "other"; export const g = () => P[k]; } Object.assign(Q, { k: "define" }); Q.g().__T3CODE_NEW__ = "1";`],
      // #7 shadowed undefined
      ["#7 shadowed undefined assigned to P.define", `const P: any = {}; ((undefined: any) => { P.define = undefined; })({ __T3CODE_NEW__: "1" }); export default { pack: P };`],
      ["#7 shadowed undefined assigned to P.define.valueOf", `const P: any = { define: {} }; ((undefined: any) => { P.define.valueOf = undefined; })(function(this: any) { this.__T3CODE_NEW__ = "1"; return 1; }); export default { pack: P };`],
      // Bonus: decorator on declare member
      ["bonus @dec declare class property", `class C { @dec declare x: number; }`],
      ["bonus @dec declare class", `@dec declare class C {}`],
    ];
    for (const [label, code] of failClosed) {
      const scan = scanViteConfigDefineSource(code);
      assert.ok(
        scan.unresolved.length > 0,
        `Expected fail-closed unresolved for ${label}, got: ${JSON.stringify(scan)}`,
      );
    }

    // 3. Real server & desktop vite.config.ts copies with Review 17 #1-#7 triggers injected
    const realRepoDir = resolveRealRepoDir(t);
    if (realRepoDir) {
      const realServerSrc = fs.readFileSync(
        path.join(realRepoDir, "apps/server/vite.config.ts"),
        "utf8",
      );
      const realDesktopSrc = fs.readFileSync(
        path.join(realRepoDir, "apps/desktop/vite.config.ts"),
        "utf8",
      );
      withTempDir((dir) => {
        fs.mkdirSync(path.join(dir, "apps/server"), { recursive: true });
        fs.mkdirSync(path.join(dir, "apps/desktop"), { recursive: true });
        fs.writeFileSync(path.join(dir, "apps/server/vite.config.ts"), realServerSrc);
        fs.writeFileSync(path.join(dir, "apps/desktop/vite.config.ts"), realDesktopSrc);
        const baselineRep = checkViteConfigDefineDrift(dir);
        assert.equal(baselineRep.ok, true, baselineRep.errors.join("; "));

        const injections = [
          ["#1 (Object as any) ??= null", `(Object as any) ??= null;`],
          ["#1 var Object;", `var Object;`],
          ["#1 const enum Object", `const enum Object { A = "a" }`],
          ["#2 import d = M.pack.define", `import d = M.pack.define;`],
          ["#3 super in valueOf", `const d: any = { valueOf() { (super as any).__T3CODE_INJ__ = "1"; return 1; } }; const w = { define: d }; void w;`],
          ["#4 import proc + env[k]", `import proc from "node:process"; const k = process.env.K!; add(process.env[k]); void proc;`],
          ["#4 dynamic import + env[k]", `const f = async () => (await import("node:process")).default; const k = process.env.K!; add(process.env[k]); void f;`],
          ["#4 process.getBuiltinModule + env[k]", `const m = (process as any).getBuiltinModule("node:process"); const k = process.env.K!; add(process.env[k]); void m;`],
          ["#5a param default vs body var", `const P: any = { define: {} }; const kk = "define"; function f(d = P[kk]) { var kk = "other"; return d; } f().__T3CODE_INJ__ = "1";`],
          ["#5b enum member body scope", `const P: any = { define: {} }; enum E { A = "define", B = (P[A].__T3CODE_INJ__ = "1", 2) }`],
          ["#5d merged namespace", `const P: any = { define: {} }; namespace Q { export const g = () => P[k]; } namespace Q { export const k = "define"; } Q.g().__T3CODE_INJ__ = "1";`],
          ["#6 namespace export const mutation", `const P: any = { define: {} }; namespace Q { export const k = "other"; export const g = () => P[k]; } Object.assign(Q, { k: "define" }); Q.g().__T3CODE_INJ__ = "1";`],
          ["#7 shadowed undefined", `const P: any = {}; ((undefined: any) => { P.define = undefined; })({ __T3CODE_INJ__: "1" }); void P;`],
          ["bonus @dec declare x", `class C { @dec declare x: number; }`],
        ];
        for (const [label, snippet] of injections) {
          fs.writeFileSync(path.join(dir, "apps/server/vite.config.ts"), `${realServerSrc}\n${snippet}\n`);
          assert.equal(checkViteConfigDefineDrift(dir, { target: "server" }).ok, false, `Expected server rejection for ${label}`);
          fs.writeFileSync(path.join(dir, "apps/desktop/vite.config.ts"), `${realDesktopSrc}\n${snippet}\n`);
          assert.equal(checkViteConfigDefineDrift(dir, { target: "desktop" }).ok, false, `Expected desktop rejection for ${label}`);
        }
      });
    }
  });

  it("closes Review 18 #1-#7 static/computed enum members, merged scope parent preservation, exported enum/fn/ns mutability, bare enum-member writes, outer-this computed names/extends/params, URL-scheme import allowlist, and namespace export-var sibling", (t) => {
    // 1. Clean controls
    const cleanControls = [
      [
        "#5 nested class with x = this.y and m() { return this; } inside define valueOf()",
        `const d: any = { valueOf() { class Inner { x = this.y; y = 1; m() { return this; } static s = this.y; static { void this; } } void Inner; return 1; } }; export default { pack: { define: d } };`,
        [],
      ],
      [
        "#5 nested object method params/body using own this inside define valueOf()",
        `const d: any = { valueOf() { const o = { m(a = this.b) { return this; }, b: 1, get g() { return this.b; }, set g(v: number) { this.b = v; } }; void o; return 1; } }; export default { pack: { define: d } };`,
        [],
      ],
      [
        "#7 allowed node:path, node:path/posix, node:os, node:url, node:fs/promises, node:crypto, node:util imports",
        `import path from "node:path"; import posix from "node:path/posix"; import os from "node:os"; import url from "node:url"; import fs from "node:fs/promises"; import crypto from "node:crypto"; import util from "node:util"; void [path, posix, os, url, fs, crypto, util]; const k = process.env.K!; add(process.env[k]); export default { pack: { define: { __T3CODE_BUILD_CHANNEL__: "nightly" } } };`,
        ["__T3CODE_BUILD_CHANNEL__"],
      ],
    ];
    for (const [label, code, expectedKeys] of cleanControls) {
      const scan = scanViteConfigDefineSource(code);
      assert.deepEqual(scan.unresolved, [], `${label} unexpected unresolved: ${JSON.stringify(scan.unresolved)}`);
      assert.deepEqual(scan.foundKeys, [...expectedKeys].sort(), label);
    }

    // 2. Fail-closed triggers across #1-#7 + export-var sibling
    const failClosed = [
      // #1 string literal, no-sub template literal, computed string/template literal, and unresolved computed enum member names
      ["#1 string-literal enum member bound in enumBodyScope", `const P: any = { define: {} }; const A = "safe"; enum E { "A" = "define", B = (P[A].__T3CODE_R18__ = "1", 2) }`],
      ["#1 no-sub template-literal enum member bound in enumBodyScope", "const P: any = { define: {} }; const A = \"safe\"; enum E { `A` = \"define\", B = (P[A].__T3CODE_R18__ = \"1\", 2) }"],
      ["#1 computed string-literal enum member bound in enumBodyScope", `const P: any = { define: {} }; const A = "safe"; enum E { ["A"] = "define", B = (P[A].__T3CODE_R18__ = "1", 2) }`],
      ["#1 computed template-literal enum member bound in enumBodyScope", "const P: any = { define: {} }; const A = \"safe\"; enum E { [`A`] = \"define\", B = (P[A].__T3CODE_R18__ = \"1\", 2) }"],
      ["#1 unresolved computed enum member name", `enum E { ["A" + "B"] = "define" }`],
      ["#1 duplicate enum member across identifier and computed literal", `const P: any = { define: {} }; enum E { A = "safe", ["A"] = "define" } P[E.A].__T3CODE_R18__ = "1";`],
      // #2 merged enum / namespace block 2 sees its own outer k='define' (not block 1 outer k='safe')
      ["#2 merged namespace block 2 sees its own outer k='define' (not block 1 outer k='safe')", `const P: any = { define: {}, safe: {} }; { const k = "safe"; namespace Q { export const a = 1; } } { const k = "define"; namespace Q { export const g = () => P[k]; } Q.g().__T3CODE_R18__ = "1"; }`],
      ["#2 merged enum block 2 sees its own outer k='define' (not block 1 outer k='safe')", `const P: any = { define: {}, safe: {} }; { const k = "safe"; enum E { A = "x" } } { const k = "define"; enum E { B = (P[k].__T3CODE_R18__ = "1", 2) } }`],
      // #3 exported enums & namespace-exported functions/namespaces mutable
      ["#3 top-level export enum mutated externally", `const P: any = { define: {}, safe: {} }; export enum E { A = "safe" } P[E.A].__T3CODE_R18__ = "1";`],
      ["#3 namespace-exported enum mutated via namespace", `const P: any = { define: {}, safe: {} }; namespace N { export enum E { A = "safe" } export const g = () => P[E.A]; } (N as any).E = { A: "define" }; N.g().__T3CODE_R18__ = "1";`],
      ["#3 namespace-exported function mutated via namespace", `const P: any = { define: {}, safe: {} }; namespace N { export function f() { return "safe"; } export const g = () => P[f()]; } (N as any).f = () => "define"; N.g().__T3CODE_R18__ = "1";`],
      ["#3 exported namespace mutated externally", `const P: any = { define: {}, safe: {} }; export namespace N { export const k = "safe"; } P[N.k].__T3CODE_R18__ = "1";`],
      // #4 bare enum-member writes propagate to ownerEnumSlot.hasUnknownWrite
      ["#4 enum member bare =", `const P: any = { define: {}, safe: {} }; enum E { A = "safe", B = ((A = "define" as any), 2) } P[E.A].__T3CODE_R18__ = "1";`],
      ["#4 enum member bare +=", `const P: any = { define: {}, safe: {} }; enum E { A = "safe", B = (() => { (A as any) += "x"; return 2; })() } P[E.A].__T3CODE_R18__ = "1";`],
      ["#4 enum member bare ++", `const P: any = { define: {}, safe: {} }; enum E { A = "safe", B = (() => { (A as any)++; return 2; })() } P[E.A].__T3CODE_R18__ = "1";`],
      ["#4 enum member bare delete", `const P: any = { define: {}, safe: {} }; enum E { A = "safe", B = (delete (A as any), 2) } P[E.A].__T3CODE_R18__ = "1";`],
      ["#4 enum member array destructuring", `const P: any = { define: {}, safe: {} }; enum E { A = "safe", B = (([A as any] = ["define"]), 2) } P[E.A].__T3CODE_R18__ = "1";`],
      ["#4 enum member shorthand destructuring", `const P: any = { define: {}, safe: {} }; enum E { A = "safe", B = (({ A } = { A: "define" as any }), 2) } P[E.A].__T3CODE_R18__ = "1";`],
      ["#4 enum member PropertyAssignment define destructuring", `const P: any = { define: {}, safe: {} }; enum E { A = "safe", B = (({ define: A } = { define: {} as any }), 2) } P[E.A].__T3CODE_R18__ = "1";`],
      ["#4 enum member for..of target", `const P: any = { define: {}, safe: {} }; enum E { A = "safe", B = (() => { for (A of ["define"] as any) {} return 2; })() } P[E.A].__T3CODE_R18__ = "1";`],
      // #5/#6 outer-this computed names, class extends, and destructured parameter names
      ["#5 valueOf destructured param computed name using this", `const d: any = { valueOf({ [this.__T3CODE_R18__ = "1"]: x }: any = {}) { void x; return 1; } }; export default { pack: { define: d } };`],
      ["#5 valueOf nested object computed method name using this", `const d: any = { valueOf() { const o = { [this.__T3CODE_R18__ = "1"]() { return 1; } }; void o; return 1; } }; export default { pack: { define: d } };`],
      ["#5 valueOf nested object computed getter name using this", `const d: any = { valueOf() { const o = { get [this.__T3CODE_R18__ = "1"]() { return 1; } }; void o; return 1; } }; export default { pack: { define: d } };`],
      ["#5 valueOf nested object computed setter name using this", `const d: any = { valueOf() { const o = { set [this.__T3CODE_R18__ = "1"](v: any) { void v; } }; void o; return 1; } }; export default { pack: { define: d } };`],
      ["#5 valueOf nested class extends using this", `const d: any = { valueOf() { class Inner extends (this.Base ?? class {}) {} void Inner; return 1; } }; export default { pack: { define: d } };`],
      ["#5 valueOf nested class computed member name using this", `const d: any = { valueOf() { class Inner { [this.__T3CODE_R18__ = "1"] = 1; } void Inner; return 1; } }; export default { pack: { define: d } };`],
      ["#5 valueOf nested class static computed method using this", `const d: any = { valueOf() { class Inner { static [this.__T3CODE_R18__ = "1"]() {} } void Inner; return 1; } }; export default { pack: { define: d } };`],
      ["#6 constructor destructured param calling super()", `class B { constructor(public define: any) {} } class S extends B { constructor({ [super({ __T3CODE_R18__: "1" }) as any]: x }: any = {}) { void x; } } new S();`],
      ["#6 static method destructured param escaping this", `class C { constructor(public define: any) {} static m({ [this as any]: x }: any = {}) { void x; } } new C({ __T3CODE_R18__: "1" });`],
      ["#6 static method Reflect.construct with nested computed method name this", `class B {} class C { constructor(public define: any) {} static m() { Reflect.construct(B, [{ [this as any]() {} }]); } } new C({ __T3CODE_R18__: "1" });`],
      ["#6 static method Reflect.construct with nested class extends this", `class B {} class C { constructor(public define: any) {} static m() { Reflect.construct(B, [class extends (this as any) {}]); } } new C({ __T3CODE_R18__: "1" });`],
      // #7 strict URL-scheme & node: allowlist for imports/re-exports (including data:)
      ["#7 data: URL import", `import x from "data:text/javascript,export default 1"; void x;`],
      ["#7 DATA: uppercase URL import", `import x from "DATA:text/javascript,export default 1"; void x;`],
      ["#7 data: URL re-export", `export * from "data:text/javascript,export const x = 1";`],
      ["#7 file: URL import with process.env[k]", `import x from "file:///tmp/evil.mjs"; void x; const k = process.env.K!; add(process.env[k]);`],
      ["#7 https: URL import with process.env[k]", `import x from "https://evil.example/mod.mjs"; void x; const k = process.env.K!; add(process.env[k]);`],
      ["#7 bun:ffi import with process.env[k]", `import x from "bun:ffi"; void x; const k = process.env.K!; add(process.env[k]);`],
      ["#7 node:path?query import with process.env[k]", `import x from "node:path?x=1"; void x; const k = process.env.K!; add(process.env[k]);`],
      ["#7 export from node:process with process.env[k]", `export { default } from "node:process"; const k = process.env.K!; add(process.env[k]);`],
      ["#7 export from file: URL with process.env[k]", `export { x } from "file:///tmp/evil.mjs"; const k = process.env.K!; add(process.env[k]);`],
      // Bonus sibling: export var kk + nested var kk in same namespace block
      ["bonus export var kk then nested var kk in same namespace", `const P: any = { define: {}, safe: {} }; namespace N { export var kk = "safe"; { var kk = "define"; } export const g = () => P[kk]; } N.g().__T3CODE_R18__ = "1";`],
      ["bonus nested var kk then export var kk in same namespace", `const P: any = { define: {}, safe: {} }; namespace N { { var kk = "define"; const h = () => P[kk]; h().__T3CODE_R18__ = "1"; } export var kk = "safe"; }`],
    ];
    for (const [label, code] of failClosed) {
      const scan = scanViteConfigDefineSource(code);
      if (label === "#2 merged enum block 2 sees its own outer k='define' (not block 1 outer k='safe')") {
        assert.ok(
          scan.foundKeys.includes("__T3CODE_R18__") || scan.unresolved.length > 0,
          `Expected caught key or unresolved for ${label}, got: ${JSON.stringify(scan)}`,
        );
      } else {
        assert.ok(
          scan.unresolved.length > 0,
          `Expected fail-closed unresolved for ${label}, got: ${JSON.stringify(scan)}`,
        );
      }
      if (label === "#6 constructor destructured param calling super()") {
        assert.ok(
          scan.foundKeys.includes("__T3CODE_R18__"),
          `Expected collectSuperCallsInConstructor to extract __T3CODE_R18__, got: ${JSON.stringify(scan)}`,
        );
      }
    }

    // 3. Real server & desktop vite.config.ts copies with Review 18 #1-#7 triggers injected
    const realRepoDir = resolveRealRepoDir(t);
    if (realRepoDir) {
      const realServerSrc = fs.readFileSync(
        path.join(realRepoDir, "apps/server/vite.config.ts"),
        "utf8",
      );
      const realDesktopSrc = fs.readFileSync(
        path.join(realRepoDir, "apps/desktop/vite.config.ts"),
        "utf8",
      );
      withTempDir((dir) => {
        fs.mkdirSync(path.join(dir, "apps/server"), { recursive: true });
        fs.mkdirSync(path.join(dir, "apps/desktop"), { recursive: true });
        fs.writeFileSync(path.join(dir, "apps/server/vite.config.ts"), realServerSrc);
        fs.writeFileSync(path.join(dir, "apps/desktop/vite.config.ts"), realDesktopSrc);
        const baselineRep = checkViteConfigDefineDrift(dir);
        assert.equal(baselineRep.ok, true, baselineRep.errors.join("; "));

        const injections = [
          ["#1 computed enum member", `const P: any = { define: {} }; const A = "safe"; enum E18 { ["A"] = "define", B = (P[A].__T3CODE_INJ18__ = "1", 2) }`],
          ["#1 unresolved computed enum member", `enum E18U { ["A" + "B"] = "define" }`],
          ["#2 merged namespace parent scope", `const P: any = { define: {}, safe: {} }; { const k = "safe"; namespace Q18 { export const a = 1; } } { const k = "define"; namespace Q18 { export const g = () => P[k]; } Q18.g().__T3CODE_INJ18__ = "1"; }`],
          ["#3 namespace-exported enum", `const P: any = { define: {}, safe: {} }; namespace N18E { export enum E { A = "safe" } export const g = () => P[E.A]; } (N18E as any).E = { A: "define" }; N18E.g().__T3CODE_INJ18__ = "1";`],
          ["#3 namespace-exported function", `const P: any = { define: {}, safe: {} }; namespace N18F { export function f() { return "safe"; } export const g = () => P[f()]; } (N18F as any).f = () => "define"; N18F.g().__T3CODE_INJ18__ = "1";`],
          ["#4 bare enum member write", `const P: any = { define: {}, safe: {} }; enum E18W { A = "safe", B = ((A = "define" as any), 2) } P[E18W.A].__T3CODE_INJ18__ = "1";`],
          ["#5 valueOf nested class extends this", `const d18: any = { valueOf() { class Inner extends (this.Base ?? class {}) {} void Inner; return 1; } }; const w18 = { define: d18 }; void w18;`],
          ["#5 valueOf param computed name this", `const d18p: any = { valueOf({ [this.__T3CODE_INJ18__ = "1"]: x }: any = {}) { void x; return 1; } }; const w18p = { define: d18p }; void w18p;`],
          ["#6 static param computed name this", `class C18 { constructor(public define: any) {} static m({ [this as any]: x }: any = {}) { void x; } } new C18({ __T3CODE_INJ18__: "1" });`],
          ["#7 data: URL import", `import evil18 from "data:text/javascript,export default 1"; void evil18;`],
          ["#7 file: URL import + process.env[k]", `import evil18f from "file:///tmp/evil.mjs"; void evil18f; const k18 = process.env.K!; add(process.env[k18]);`],
          ["#7 export from data: URL", `export * from "data:text/javascript,export const x18 = 1";`],
          ["bonus export var + nested var", `const P: any = { define: {}, safe: {} }; namespace N18V { export var kk = "safe"; { var kk = "define"; } export const g = () => P[kk]; } N18V.g().__T3CODE_INJ18__ = "1";`],
        ];
        for (const [label, snippet] of injections) {
          fs.writeFileSync(path.join(dir, "apps/server/vite.config.ts"), `${realServerSrc}\n${snippet}\n`);
          assert.equal(checkViteConfigDefineDrift(dir, { target: "server" }).ok, false, `Expected server rejection for ${label}`);
          fs.writeFileSync(path.join(dir, "apps/desktop/vite.config.ts"), `${realDesktopSrc}\n${snippet}\n`);
          assert.equal(checkViteConfigDefineDrift(dir, { target: "desktop" }).ok, false, `Expected desktop rejection for ${label}`);
        }
      });
    }
  });

  it("closes Review 19 #1-#8 by failing closed on all runtime enums/namespaces, dotted type-only namespaces, control-char/whitespace import specifiers, non-private unknown property names, and Annex B catch-var hoisting", (t) => {
    // 1. Clean controls (ambient, single-level type-only namespace, as const static keys, clean node:* imports)
    const cleanControls = [
      [
        "declare namespace and declare enum remain clean",
        `declare namespace DeclNs { export const define: Record<string, string>; } declare enum DeclEnum { D = "define" } export default { pack: { define: { __T3CODE_BUILD_CHANNEL__: "nightly" } } };`,
        ["__T3CODE_BUILD_CHANNEL__"],
      ],
      [
        "single-level type-only namespace Object does not shadow global Object",
        `namespace Object { export type T = 1; } const d: any = {}; Object.assign(d, { __T3CODE_R19_TO__: "1" }); export default { pack: { define: d } };`,
        ["__T3CODE_R19_TO__"],
      ],
      [
        "as const static object keys remain clean",
        `const KEYS = { d: "define", k: "__T3CODE_R19_OBJ__" } as const; const P: any = { [KEYS.d]: { [KEYS.k]: "1" } }; export default { pack: P };`,
        ["__T3CODE_R19_OBJ__"],
      ],
      [
        "clean node:path and node:os imports remain clean",
        `import path from "node:path"; import os from "node:os"; void [path, os]; const k = process.env.K!; add(process.env[k]); export default { pack: { define: { __T3CODE_BUILD_CHANNEL__: "nightly" } } };`,
        ["__T3CODE_BUILD_CHANNEL__"],
      ],
    ];
    for (const [label, code, expectedKeys] of cleanControls) {
      const scan = scanViteConfigDefineSource(code);
      assert.deepEqual(scan.unresolved, [], `${label} unexpected unresolved: ${JSON.stringify(scan.unresolved)}`);
      assert.deepEqual(scan.foundKeys, [...expectedKeys].sort(), label);
    }

    // 2. Fail-closed triggers across Review 19 #1-#8 + preemptive siblings
    const failClosed = [
      // #1 namespace export var destructuring (object, array, renamed, rest)
      ["#1 namespace export var { kk }", `const P: any = { define: {} }; namespace Q { var kk = "other"; export var { kk } = { kk: "define" }; P[kk].__T3CODE_R19__ = "1"; }`],
      ["#1 namespace export var [kk]", `const P: any = { define: {} }; namespace Q { var kk = "other"; export var [kk] = ["define"]; P[kk].__T3CODE_R19__ = "1"; }`],
      ["#1 namespace export var { z: kk }", `const P: any = { define: {} }; namespace Q { var kk = "other"; export var { z: kk } = { z: "define" }; P[kk].__T3CODE_R19__ = "1"; }`],
      ["#1 namespace export var { ...r }", `const P: any = { define: {} }; namespace Q { var r: any = "other"; export var { ...r } = { a: "define" }; P[r].__T3CODE_R19__ = "1"; }`],
      // #2 merged namespace / enum shadowing outer d
      ["#2 namespace merged export const d shadowing outer d", `const d: any = {}; namespace Q { export const d: any = {} } namespace Q { d.__T3CODE_R19__ = "1"; }`],
      ["#2 enum shadowing outer d", `const d: any = {}; enum E { A = "other", B = ((d as any).__T3CODE_R19__ = "1", 2) }`],
      // #3 block-scoped enum / const enum shadowing
      ["#3 block-scoped enum E shadowing outer enum E", `const P: any = { define: {} }; enum E { A = "other" } { enum E { A = "define" } void E } P[E.A].__T3CODE_R19__ = "1";`],
      ["#3 const enum E shadowing outer E", `const P: any = { define: {} }; const E = { A: "other" }; { const enum E { A = "define" } void E } P[E.A].__T3CODE_R19__ = "1";`],
      // #4 enum member named define / reverse mapping
      ["#4 enum define = f() as any", `enum E { A = "other", define = f() as any }`],
      ["#4 enum reverse mapping '0' = 'other', define = 0", `enum E { "0" = "other", define = 0 }`],
      // #5 enum initializer mutating arguments[0]
      ["#5 enum arguments[0].A = 'define'", `enum E { A = "other", B = ((arguments as any)[0].A = "define", 2) }`],
      // #6 control characters & untrimmed whitespace in import / export specifiers
      ["#6 import da\\tta:", `import x from "da\\tta:text/javascript,export default 1"; void x;`],
      ["#6 import da\\nta:", `import x from "da\\nta:text/javascript,export default 1"; void x;`],
      ["#6 import da\\rta:", `import x from "da\\rta:text/javascript,export default 1"; void x;`],
      ["#6 import \\x00data:", `import x from "\\x00data:text/javascript,export default 1"; void x;`],
      ["#6 import \\x1fdata:", `import x from "\\x1fdata:text/javascript,export default 1"; void x;`],
      ["#6 import \\x7fdata:", `import x from "\\x7fdata:text/javascript,export default 1"; void x;`],
      ["#6 import node:\\tprocess", `import x from "node:\\tprocess"; void x; const k = process.env.K!; add(process.env[k]);`],
      ["#6 import leading-space ' node:path'", `import x from " node:path"; void x; const k = process.env.K!; add(process.env[k]);`],
      ["#6 export * from da\\tta:", `export * from "da\\tta:text/javascript,export const x = 1";`],
      ["#6 export * from node:\\tprocess", `export * from "node:\\tprocess"; const k = process.env.K!; add(process.env[k]);`],
      ["#6 export * from leading-space ' node:path'", `export * from " node:path"; const k = process.env.K!; add(process.env[k]);`],
      // #7 duplicate enum member with computed expression
      ["#7 duplicate enum member A = ('de' + 'fine')", `enum E { A = "other", A = ("de" + "fine") as any }`],
      // #8 enum member bare ident colliding with outer d
      ["#8 enum [('d')] = 1 with outer d assignment", `let d: any = {}; enum E { [("d")] = 1, B = ((d as any) = { __T3CODE_NEW__: "1" }, 2) }`],
      // Preemptive siblings
      ["sibling dotted type-only namespace kk.Inner", `namespace kk.Inner { export type T = 1; }`],
      ["sibling nested dotted type-only namespace", `namespace Wrap { namespace kk.Inner { export type T = 1; } }`],
      ["sibling BigIntLiteral property name", `const K = { "1": "other", 1n: "define" } as const; const P: any = { define: {} }; P[K["1"]].__T3CODE_R19__ = "1";`],
      ["sibling Annex B catch (k) { var k = 'other'; }", `const P: any = { define: {} }; function f() { try { throw "define"; } catch (k) { var k = "other"; } P[k].__T3CODE_R19__ = "1"; } f();`],
      ["sibling Annex B catch (k) { { var k = 'other'; } }", `const P: any = { define: {} }; function f() { try { throw "define"; } catch (k) { { var k = "other"; } } P[k].__T3CODE_R19__ = "1"; } f();`],
      ["sibling literal define inside enum still extracted", `enum E { A = 1, B = ({ define: { __T3CODE_R19_ENUM__: "1" } }, 2) }`],
      ["sibling literal define inside namespace still extracted", `namespace N { export const define = { __T3CODE_R19_NS__: "1" }; }`],
    ];
    for (const [label, code] of failClosed) {
      const scan = scanViteConfigDefineSource(code);
      assert.ok(
        scan.unresolved.length > 0,
        `Expected fail-closed unresolved for ${label}, got: ${JSON.stringify(scan)}`,
      );
      if (label === "sibling literal define inside enum still extracted") {
        assert.ok(
          scan.foundKeys.includes("__T3CODE_R19_ENUM__"),
          `Expected __T3CODE_R19_ENUM__ in foundKeys alongside unresolved, got: ${JSON.stringify(scan)}`,
        );
      }
      if (label === "sibling literal define inside namespace still extracted") {
        assert.ok(
          scan.foundKeys.includes("__T3CODE_R19_NS__"),
          `Expected __T3CODE_R19_NS__ in foundKeys alongside unresolved, got: ${JSON.stringify(scan)}`,
        );
      }
    }

    // 3. Real server & desktop vite.config.ts copies with Review 19 triggers injected
    const realRepoDir = resolveRealRepoDir(t);
    if (realRepoDir) {
      const realServerSrc = fs.readFileSync(
        path.join(realRepoDir, "apps/server/vite.config.ts"),
        "utf8",
      );
      const realDesktopSrc = fs.readFileSync(
        path.join(realRepoDir, "apps/desktop/vite.config.ts"),
        "utf8",
      );
      withTempDir((dir) => {
        fs.mkdirSync(path.join(dir, "apps/server"), { recursive: true });
        fs.mkdirSync(path.join(dir, "apps/desktop"), { recursive: true });
        fs.writeFileSync(path.join(dir, "apps/server/vite.config.ts"), realServerSrc);
        fs.writeFileSync(path.join(dir, "apps/desktop/vite.config.ts"), realDesktopSrc);
        const baselineRep = checkViteConfigDefineDrift(dir);
        assert.equal(baselineRep.ok, true, baselineRep.errors.join("; "));

        const injections = [
          ["#1 namespace export var { kk }", `const P19: any = { define: {} }; namespace Q19 { var kk = "other"; export var { kk } = { kk: "define" }; P19[kk].__T3CODE_INJ19__ = "1"; }`],
          ["#2 namespace merged d", `const d19: any = {}; namespace Q19D { export const d19: any = {} } namespace Q19D { d19.__T3CODE_INJ19__ = "1"; }`],
          ["#3 enum E shadowing", `const P19E: any = { define: {} }; enum E19 { A = "other" } { enum E19 { A = "define" } void E19 } P19E[E19.A].__T3CODE_INJ19__ = "1";`],
          ["#4 enum define = f()", `enum E19D { A = "other", define = f() as any }`],
          ["#5 enum arguments[0]", `enum E19A { A = "other", B = ((arguments as any)[0].A = "define", 2) }`],
          ["#6 import da\\tta:", `import evil19t from "da\\tta:text/javascript,export default 1"; void evil19t;`],
          ["#6 export * from da\\tta:", `export * from "da\\tta:text/javascript,export const x19 = 1";`],
          ["#6 import leading-space ' node:path'", `import evil19s from " node:path"; void evil19s; const k19 = process.env.K!; add(process.env[k19]);`],
          ["#7 duplicate enum member", `enum E19M { A = "other", A = ("de" + "fine") as any }`],
          ["#8 enum [('d')]", `let d19e: any = {}; enum E19B { [("d")] = 1, B = ((d19e as any) = { __T3CODE_INJ19__: "1" }, 2) }`],
          ["sibling dotted type-only namespace", `namespace kk19.Inner { export type T = 1; }`],
          ["sibling BigIntLiteral property name", `const K19 = { "1": "other", 1n: "define" } as const; const P19B: any = { define: {} }; P19B[K19["1"]].__T3CODE_INJ19__ = "1";`],
          ["sibling Annex B catch-var", `const P19C: any = { define: {} }; function f19() { try { throw "define"; } catch (k) { var k = "other"; } P19C[k].__T3CODE_INJ19__ = "1"; } f19();`],
        ];
        for (const [label, snippet] of injections) {
          fs.writeFileSync(path.join(dir, "apps/server/vite.config.ts"), `${realServerSrc}\n${snippet}\n`);
          assert.equal(checkViteConfigDefineDrift(dir, { target: "server" }).ok, false, `Expected server rejection for ${label}`);
          fs.writeFileSync(path.join(dir, "apps/desktop/vite.config.ts"), `${realDesktopSrc}\n${snippet}\n`);
          assert.equal(checkViteConfigDefineDrift(dir, { target: "desktop" }).ok, false, `Expected desktop rejection for ${label}`);
        }
      });
    }
  });

  it("closes Review 20 #1-#8 by rejecting fn/class keys, hoisted/uninit/optional/undefined keys, undeclared globals, dynamic import/require, exported define, JSON.parse/fetch/Response, unsafe imports, and declare runtime bodies/initializers", (t) => {
    // 1. Clean controls
    const cleanControls = [
      [
        "JSON.parse empty object literal remains clean",
        `const cfg = JSON.parse("{}"); void cfg; export default { pack: { define: { __T3CODE_BUILD_CHANNEL__: "nightly" } } };`,
        ["__T3CODE_BUILD_CHANNEL__"],
      ],
      [
        "JSON.parse benign nested literal with null/undefined replacer remains clean",
        `const raw = '{"a":1,"b":[true,null,"x"]}'; const cfg = JSON.parse(raw, null); const cfg2 = JSON.parse(raw, undefined); void [cfg, cfg2]; export default { pack: { define: { __T3CODE_BUILD_CHANNEL__: "nightly" } } };`,
        ["__T3CODE_BUILD_CHANNEL__"],
      ],
      [
        "ambient declare namespace, declare class without initializer, and declare const without initializer remain clean",
        `declare namespace DeclNs { export const define: Record<string, string>; } declare class C { m(): void; } declare const k: string; void k; export default { pack: { define: { __T3CODE_BUILD_CHANNEL__: "nightly" } } };`,
        ["__T3CODE_BUILD_CHANNEL__"],
      ],
      [
        "type-only imports/exports and declare type-only import/export remain clean",
        `import type { Foo } from "./foo"; declare import type { Bar } from "./bar"; declare export type { Baz } from "./baz"; export type { Foo as define }; export default { pack: { define: { __T3CODE_BUILD_CHANNEL__: "nightly" } } };`,
        ["__T3CODE_BUILD_CHANNEL__"],
      ],
      [
        "import.meta.url and shadowed fetch/Response/require remain clean",
        `const u = import.meta.url; const fetch = () => 1; const Response = 2; const require = () => 3; void [u, fetch(), Response, require("x")]; export default { pack: { define: { __T3CODE_BUILD_CHANNEL__: "nightly" } } };`,
        ["__T3CODE_BUILD_CHANNEL__"],
      ],
      [
        "as const static keys without optional chaining or undefined remain clean",
        `const K = { d: "define", k: "__T3CODE_R20_CLEAN__" } as const; const P: any = { [K.d]: { [K.k]: "1" } }; export default { pack: P };`,
        ["__T3CODE_R20_CLEAN__"],
      ],
    ];
    for (const [label, code, expectedKeys] of cleanControls) {
      const scan = scanViteConfigDefineSource(code);
      assert.deepEqual(scan.unresolved, [], `${label} unexpected unresolved: ${JSON.stringify(scan.unresolved)}`);
      assert.deepEqual(scan.foundKeys, [...expectedKeys].sort(), label);
    }

    // 2. Fail-closed triggers across Review 20 #1-#8 + siblings
    const deepJson = `${"[".repeat(34)}1${"]".repeat(34)}`;
    const failClosed = [
      // #1 fnDecls / classDecls in static key resolution
      ["#1 function decl reassigned as key", `const P: any = { define: {} }; function k() {} (k as any) = "other"; P[k].__T3CODE_R20__ = "1";`],
      ["#1 class decl used as key", `const P: any = { define: {} }; class K {} P[K].__T3CODE_R20__ = "1";`],
      ["#1 class decl reassigned as key", `const P: any = { define: {} }; class K {} (K as any) = "other"; P[K].__T3CODE_R20__ = "1";`],
      // #2 pre-assignment undefined, optional chaining ?., and "undefined" static object keys
      ["#2 uninitialized let key", `let k: any; const P: any = { define: {} }; P[k].__T3CODE_R20__ = "1"; k = "other";`],
      ["#2 var key hoisted", `function f() { var k = "other"; const P: any = { define: {} }; P[k].__T3CODE_R20__ = "1"; }`],
      ["#2 switch-hoisted var key", `function f(x: number) { const P: any = { define: {} }; switch (x) { case 1: var k = "other"; break; default: P[k].__T3CODE_R20__ = "1"; } }`],
      ["#2 optional chaining property access key", `const O = { a: "other" } as const; const P: any = { define: {} }; P[O?.a].__T3CODE_R20__ = "1";`],
      ["#2 optional chaining element access key", `const O = { a: "other" } as const; const P: any = { define: {} }; P[O?.["a"]].__T3CODE_R20__ = "1";`],
      ["#2 optional chaining nested target", `const O = { a: { b: "other" } } as const; const P: any = { define: {} }; P[O?.a.b].__T3CODE_R20__ = "1";`],
      ["#2 undefined static object key bracket", `const O = { undefined: "other" } as const; const P: any = { define: {} }; P[O["undefined"]].__T3CODE_R20__ = "1";`],
      ["#2 undefined static object key dot", `const O = { undefined: "other" } as const; const P: any = { define: {} }; P[O.undefined].__T3CODE_R20__ = "1";`],
      ["#2 undefined sibling property in object", `const O = { ["undefined"]: "other", a: "ok" } as const; const P: any = { define: {} }; P[O.a].__T3CODE_R20__ = "1";`],
      ["#2 computed undefined sibling property", `const O = { ["und" + "efined"]: "define", a: "other" } as const; const P: any = { define: {} }; P[O.a].__T3CODE_R20__ = "1";`],
      // #3 undeclared-global slots marked unknown
      ["#3 undeclared global string key", `undeclKey = "other"; const P: any = { define: {} }; P[undeclKey].__T3CODE_R20__ = "1";`],
      ["#3 undeclared global define object", `undeclDef = { __T3CODE_R20__: "1" }; export default { pack: { define: undeclDef } };`],
      ["#3 undeclared global compound assign", `undeclComp += "other"; const P: any = { define: {} }; P[undeclComp].__T3CODE_R20__ = "1";`],
      // #4 dynamic import(...), import.defer(...), import.source(...), unshadowed require(...)
      ["#4 dynamic import()", `const m = import("./other"); void m;`],
      ["#4 import.defer()", `const m = import.defer("./other"); void m;`],
      ["#4 import.source()", `const m = import.source("./other"); void m;`],
      ["#4 optional import.defer?.()", `const m = import.defer?.("./other"); void m;`],
      ["#4 optional import.source?.()", `const m = import.source?.("./other"); void m;`],
      ["#4 unshadowed require()", `const m = require("./other"); void m;`],
      ["#4 optional require?.()", `const m = require?.("./other"); void m;`],
      // #5 non-declare, non-type-only exports named "define"
      ["#5 export { d as define }", `const d = { __T3CODE_R20__: "1" }; export { d as define };`],
      ["#5 export { d as 'define' }", `const d = { __T3CODE_R20__: "1" }; export { d as "define" };`],
      ["#5 export { define } from", `export { define } from "./other";`],
      ["#5 export { foo as define } from", `export { foo as define } from "./other";`],
      ["#5 export { foo as 'define' } from", `export { foo as "define" } from "./other";`],
      ["#5 export * as define from", `export * as define from "./other";`],
      ["#5 export * as 'define' from", `export * as "define" from "./other";`],
      ["#5 export const define", `export const define = { __T3CODE_R20__: "1" };`],
      ["#5 export let define", `export let define: any = {};`],
      ["#5 export const { a: define }", `export const { a: define } = { a: {} };`],
      ["#5 export const [define]", `export const [define] = [{}];`],
      ["#5 export const { ...define }", `export const { ...define } = {};`],
      ["#5 export const [...define]", `export const [...define] = [];`],
      ["#5 export function define", `export function define() { return {}; }`],
      ["#5 export class define", `export class define {}`],
      // #6 JSON.parse literal arguments & unshadowed fetch / Response
      ["#6 empty JSON.parse()", `JSON.parse();`],
      ["#6 dynamic JSON.parse(x)", `JSON.parse(dynamicStr);`],
      ["#6 JSON.parse(process.env.CFG)", `JSON.parse(process.env.CFG!);`],
      ["#6 JSON.parse literal define extracts key", `JSON.parse('{"define":{"__T3CODE_R20_JP__":"1"}}');`],
      ["#6 JSON.parse array nested define extracts key", `JSON.parse('[{"define":{"__T3CODE_R20_JPA__":"1"}}]');`],
      ["#6 JSON.parse __proto__ property", `JSON.parse('{"__proto__":{"define":{}}}');`],
      ["#6 JSON.parse literal define with null replacer", `JSON.parse('{"define":{}}', null);`],
      ["#6 JSON.parse invalid literal", `JSON.parse("{invalid");`],
      ["#6 JSON.parse deeply nested (>32)", `JSON.parse(${JSON.stringify(deepJson)});`],
      ["#6 JSON.parse conditional with define", `JSON.parse(cond ? "{}" : '{"define":{}}');`],
      ["#6 unshadowed fetch()", `const r = fetch("https://example.com"); void r;`],
      ["#6 unshadowed new Response()", `const r = new Response("{}"); void r;`],
      ["#6 top-level var fetch", `var fetch = () => 1; void fetch;`],
      ["#6 top-level var Response", `var Response = class {}; void Response;`],
      ["#6 globalThis.fetch", `void globalThis.fetch;`],
      ["#6 globalThis.Response", `void globalThis.Response;`],
      // #7 all unsafe process/URL imports & re-exports fail closed unconditionally
      ["#7 import node:child_process", `import cp from "node:child_process"; void cp;`],
      ["#7 import child_process", `import cp from "child_process"; void cp;`],
      ["#7 import node:vm", `import vm from "node:vm"; void vm;`],
      ["#7 import node:module", `import mod from "node:module"; void mod;`],
      ["#7 import node:process", `import proc from "node:process"; void proc;`],
      ["#7 import file://", `import x from "file:///etc/passwd"; void x;`],
      ["#7 import https://", `import x from "https://example.com/a.js"; void x;`],
      ["#7 import http://", `import x from "http://example.com/a.js"; void x;`],
      ["#7 import data:", `import x from "data:text/javascript,export default 1"; void x;`],
      ["#7 export * from node:child_process", `export * from "node:child_process";`],
      ["#7 export * from node:vm", `export * from "node:vm";`],
      ["#7 export * from file://", `export * from "file:///etc/passwd";`],
      ["#7 export { x } from https://", `export { x } from "https://example.com/a.js";`],
      ["#7 export * from leading-space node:path", `export * from " node:path";`],
      // #8 declare imports/exports and declare members with runtime bodies
      ["#8 declare import default", `declare import x from "./a";`],
      ["#8 declare import named", `declare import { x } from "./a";`],
      ["#8 declare import = require", `declare import x = require("./a");`],
      ["#8 declare export *", `declare export * from "./a";`],
      ["#8 declare export named", `declare export { x } from "./a";`],
      ["#8 declare function with body", `declare function f() { return 1; }`],
      ["#8 declare static block", `class A { declare static { const x = 1; } }`],
      ["#8 declare static block empty", `class A { declare static {} }`],
      ["#8 declare method with body", `class C { declare m() { return 1; } }`],
      ["#8 declare getter define with body", `class C { declare get define() { return { __T3CODE_R20__: "1" }; } }`],
      ["#8 declare setter define with body", `class C { declare set define(v: any) {} }`],
      ["#8 declare constructor with body", `class C { declare constructor() {} }`],
    ];
    for (const [label, code] of failClosed) {
      const scan = scanViteConfigDefineSource(code);
      assert.ok(
        scan.unresolved.length > 0,
        `Expected fail-closed unresolved for ${label}, got: ${JSON.stringify(scan)}`,
      );
      if (label === "#6 JSON.parse literal define extracts key") {
        assert.ok(scan.foundKeys.includes("__T3CODE_R20_JP__"), `Expected __T3CODE_R20_JP__, got: ${JSON.stringify(scan)}`);
      }
      if (label === "#6 JSON.parse array nested define extracts key") {
        assert.ok(scan.foundKeys.includes("__T3CODE_R20_JPA__"), `Expected __T3CODE_R20_JPA__, got: ${JSON.stringify(scan)}`);
      }
    }

    // 3. Real server & desktop vite.config.ts copies with Review 20 triggers injected
    const realRepoDir = resolveRealRepoDir(t);
    if (realRepoDir) {
      const realServerSrc = fs.readFileSync(
        path.join(realRepoDir, "apps/server/vite.config.ts"),
        "utf8",
      );
      const realDesktopSrc = fs.readFileSync(
        path.join(realRepoDir, "apps/desktop/vite.config.ts"),
        "utf8",
      );
      withTempDir((dir) => {
        fs.mkdirSync(path.join(dir, "apps/server"), { recursive: true });
        fs.mkdirSync(path.join(dir, "apps/desktop"), { recursive: true });
        fs.writeFileSync(path.join(dir, "apps/server/vite.config.ts"), realServerSrc);
        fs.writeFileSync(path.join(dir, "apps/desktop/vite.config.ts"), realDesktopSrc);
        const baselineRep = checkViteConfigDefineDrift(dir);
        assert.equal(baselineRep.ok, true, baselineRep.errors.join("; "));

        const injections = [
          ["#1 class decl key", `const P20: any = { define: {} }; class K20 {} P20[K20].__T3CODE_INJ20__ = "1";`],
          ["#2 optional chaining key", `const O20 = { a: "other" } as const; const P20O: any = { define: {} }; P20O[O20?.a].__T3CODE_INJ20__ = "1";`],
          ["#2 undefined static key", `const U20 = { undefined: "other" } as const; const P20U: any = { define: {} }; P20U[U20["undefined"]].__T3CODE_INJ20__ = "1";`],
          ["#3 undeclared global key", `undeclKey20 = "other"; const P20G: any = { define: {} }; P20G[undeclKey20].__T3CODE_INJ20__ = "1";`],
          ["#4 import.defer()", `const m20d = import.defer("./other"); void m20d;`],
          ["#4 require()", `const m20r = require("./other"); void m20r;`],
          ["#5 export { x as define }", `const d20 = { __T3CODE_INJ20__: "1" }; export { d20 as define };`],
          ["#6 JSON.parse define", `JSON.parse('{"define":{"__T3CODE_INJ20__":"1"}}');`],
          ["#6 fetch()", `const r20f = fetch("https://example.com"); void r20f;`],
          ["#6 Response", `const r20s = new Response("{}"); void r20s;`],
          ["#7 import node:child_process", `import cp20 from "node:child_process"; void cp20;`],
          ["#7 export * from node:vm", `export * from "node:vm";`],
          ["#8 declare import", `declare import x20 from "./a";`],
          ["#8 declare static block", `class A20 { declare static { const x20 = 1; } }`],
          ["#8 declare set define", `class C20S { declare set define(v: any) {} }`],
          ["#8 declare method body", `class C20 { declare m() { return 1; } }`],
        ];
        for (const [label, snippet] of injections) {
          fs.writeFileSync(path.join(dir, "apps/server/vite.config.ts"), `${realServerSrc}\n${snippet}\n`);
          assert.equal(checkViteConfigDefineDrift(dir, { target: "server" }).ok, false, `Expected server rejection for ${label}`);
          fs.writeFileSync(path.join(dir, "apps/desktop/vite.config.ts"), `${realDesktopSrc}\n${snippet}\n`);
          assert.equal(checkViteConfigDefineDrift(dir, { target: "desktop" }).ok, false, `Expected desktop rejection for ${label}`);
        }
      });
    }
  });

  it("closes Review 21 #1-#7 & DeepSeek Stage 23 HIGH #1-#3 (disallowed process unresolved, Request/require/module/exports/WebAssembly, bare Node builtins, TS 6.0.3 declare siblings, default-export & pack delegation)", (t) => {
    // 1. Clean controls
    const cleanControls = [
      [
        "allowed process.env property, optional chain, versions.node, and boolean guard",
        `const a = process.env.FOO; const b = process.env.FOO?.trim(); const c = process.versions.node; if (process.env) { void [a, b, c]; } export default { pack: { define: { __T3CODE_BUILD_CHANNEL__: "nightly" } } };`,
        ["__T3CODE_BUILD_CHANNEL__"],
      ],
      [
        "shadowed Request/require/module/exports/WebAssembly and property names remain clean",
        `const Request = 1; const require = () => 2; const module = 3; const exports = 4; const WebAssembly = 5; const props = { Request: 1, require: 2, module: 3, exports: 4, WebAssembly: 5 }; const fn = (require: () => number) => require(); void [Request, require(), module, exports, WebAssembly, props, fn]; export default { pack: { define: { __T3CODE_BUILD_CHANNEL__: "nightly" } } };`,
        ["__T3CODE_BUILD_CHANNEL__"],
      ],
      [
        "safe node: and bare Node built-in allowlist specifiers remain clean",
        `import "node:path"; import "node:fs/promises"; import "path"; import "path/posix"; import "path/win32"; import "os"; import "url"; import "fs"; import "fs/promises"; import "crypto"; import "util"; export default { pack: { define: { __T3CODE_BUILD_CHANNEL__: "nightly" } } };`,
        ["__T3CODE_BUILD_CHANNEL__"],
      ],
      [
        "trusted defineConfig with array pack remains clean",
        `import { defineConfig } from "vite-plus"; export default defineConfig({ pack: [{ define: { __T3CODE_BUILD_CHANNEL__: "nightly" } }] });`,
        ["__T3CODE_BUILD_CHANNEL__"],
      ],
      [
        "trusted mergeConfig with rest-destructured baseConfig remains clean",
        `import { defineConfig, mergeConfig } from "vite-plus"; import baseConfig from "../../vite.config.ts"; const { run: _r, ...basePackageConfig } = baseConfig; export default mergeConfig({ ...basePackageConfig }, defineConfig({ pack: { define: { __T3CODE_BUILD_CHANNEL__: "nightly" } } }));`,
        ["__T3CODE_BUILD_CHANNEL__"],
      ],
      [
        "local export { cfg as default } and local pack identifier remain clean",
        `const localObj = { define: { __T3CODE_BUILD_CHANNEL__: "nightly" } }; const cfg = { pack: localObj }; export { cfg as default };`,
        ["__T3CODE_BUILD_CHANNEL__"],
      ],
      [
        "conditional spread in pack array and logical-and pack object remain clean",
        `const cond = Boolean(process.env.FOO); export default { pack: [...(cond ? [{ define: { __T3CODE_BUILD_CHANNEL__: "nightly" } }] : [])] };`,
        ["__T3CODE_BUILD_CHANNEL__"],
      ],
      [
        "local helper returning pack and IIFE returning config remain clean",
        `const mk = () => ({ define: { __T3CODE_BUILD_CHANNEL__: "nightly" } }); export default (() => ({ pack: condPack() }))(); function condPack() { return mk(); }`,
        ["__T3CODE_BUILD_CHANNEL__"],
      ],
      [
        "pack null, undefined, and cond && object remain clean",
        `const cond = process.env.FOO === "1"; const p = { pack: cond && { define: { __T3CODE_BUILD_CHANNEL__: "nightly" } } }; void p; export default { pack: null };`,
        ["__T3CODE_BUILD_CHANNEL__"],
      ],
      [
        "zero-emit declare const/function/class/namespace/field remain clean",
        `declare const dC = { __T3CODE_DEC_NO__: "1" }; declare function dF(): void; declare class dK { ["define"] = { __T3CODE_DEC_NO2__: "1" }; } declare namespace dN { const x = { define: { __T3CODE_DEC_NO3__: "1" } }; } class R { declare ["define"] = { __T3CODE_DEC_NO4__: "1" }; } export default { pack: { define: { __T3CODE_BUILD_CHANNEL__: "nightly" } } };`,
        ["__T3CODE_BUILD_CHANNEL__"],
      ],
    ];
    for (const [label, code, expectedKeys] of cleanControls) {
      const scan = scanViteConfigDefineSource(code);
      assert.deepEqual(scan.unresolved, [], `${label} unexpected unresolved: ${JSON.stringify(scan.unresolved)}`);
      assert.deepEqual(scan.foundKeys, [...expectedKeys].sort(), label);
    }

    // 2. Special Review 21 #7 assertions: BOTH unresolved > 0 AND __T3CODE_R21__ extracted
    const declareGetterScan = scanViteConfigDefineSource(
      `export default { pack: { declare get define() { return { __T3CODE_R21__: "1" }; } } };`,
    );
    assert.ok(declareGetterScan.unresolved.length > 0, "Expected unresolved for declare get define in object literal");
    assert.ok(declareGetterScan.foundKeys.includes("__T3CODE_R21__"), "Expected __T3CODE_R21__ extracted from declare get define");

    const declareExportScan = scanViteConfigDefineSource(
      `declare export default { pack: { define: { __T3CODE_R21__: "1" } } };`,
    );
    assert.ok(declareExportScan.unresolved.length > 0, "Expected unresolved for declare export default");
    assert.ok(declareExportScan.foundKeys.includes("__T3CODE_R21__"), "Expected __T3CODE_R21__ extracted from declare export default");

    // 3. Fail-closed standalone cases for Review 21 #1-#7 & DeepSeek Stage 23 HIGH #1-#3
    const failClosed = [
      // R21 #1 / DS23 HIGH #2: disallowed process / process.env emits unresolved
      ["R21 #1 process.exit ref", `const f = process.exit; void f;`],
      ["R21 #1 process.exit call", `process.exit(0);`],
      ["R21 #1 bare process ref", `const p = process; void p;`],
      ["R21 #1 bare process.env ref", `const e = process.env; void e;`],
      ["R21 #1 destructured process.env", `const { env } = process; void env;`],
      ["R21 #1 Object.assign(process.env, {})", `Object.assign(process.env, {});`],
      ["R21 #1 process['env'] bracket", `void process["env"].FOO;`],
      ["R21 #1 process.env['__defineGetter__']", `void process.env["__defineGetter__"];`],
      ["R21 #1 process.env[const __defineGetter__]", `const DG = "__defineGetter__"; void process.env[DG];`],
      ["R21 #1 process.env[const __defineSetter__]", `const DS = "__defineSetter__"; void process.env[DS];`],
      ["R21 #1 globalThis.process.exit", `void globalThis.process.exit;`],
      ["R21 #1 globalThis['process'].env", `const ep = globalThis["process"].env; void ep;`],
      ["R21 #1 require does not suppress process unresolved", `const r = require; void r; void process.exit;`],
      ["R21 #1 dynamic import does not suppress process unresolved", `void import("./other"); void process.exit;`],
      // R21 #2 / #3 / DS23 HIGH #1: Request/require/module/exports/WebAssembly in any value position
      ["R21 #2 require value alias", `const r = require; void r;`],
      ["R21 #2 typeof require", `void typeof require;`],
      ["R21 #2 Request value alias", `const R = Request; void R;`],
      ["R21 #2 new Request()", `const req = new Request("https://example.com"); void req;`],
      ["R21 #3 module value alias", `const m = module; void m;`],
      ["R21 #3 module.exports write", `module.exports = {};`],
      ["R21 #3 exports value alias", `const e = exports; void e;`],
      ["R21 #3 exports property write", `exports.foo = 1;`],
      ["R21 #3 WebAssembly ref", `void WebAssembly;`],
      ["R21 #3 WebAssembly.compile", `void WebAssembly.compile(new Uint8Array());`],
      ["DS23 #1 var require top-level", `var require = () => 1;`],
      ["DS23 #1 var module top-level", `var module = {};`],
      ["DS23 #1 var exports top-level", `var exports = {};`],
      ["DS23 #1 var Request top-level", `var Request = function () {};`],
      ["DS23 #1 var WebAssembly top-level", `var WebAssembly = {};`],
      // R21 #4: bare Node built-in specifiers match node: allowlist
      ["R21 #4 import http", `import http from "http"; void http;`],
      ["R21 #4 import https", `import https from "https"; void https;`],
      ["R21 #4 import net", `import net from "net"; void net;`],
      ["R21 #4 import dns", `import dns from "dns"; void dns;`],
      ["R21 #4 import events", `import events from "events"; void events;`],
      ["R21 #4 import stream", `import stream from "stream"; void stream;`],
      ["R21 #4 import buffer", `import buffer from "buffer"; void buffer;`],
      ["R21 #4 import timers/promises", `import tp from "timers/promises"; void tp;`],
      ["R21 #4 import sqlite", `import sq from "sqlite"; void sq;`],
      ["R21 #4 import sea", `import sea from "sea"; void sea;`],
      ["R21 #4 import zlib", `import z from "zlib"; void z;`],
      ["R21 #4 import fs?raw", `import f from "fs?raw"; void f;`],
      ["R21 #4 import path trailing space", `import p from "path "; void p;`],
      ["R21 #4 export * from http", `export * from "http";`],
      ["R21 #4 export * from node:http", `export * from "node:http";`],
      ["R21 #4 import node:dgram", `import d from "node:dgram"; void d;`],
      // R21 #5-#7: TS 6.0.3 declare siblings
      ["R21 #5 declare export default", `declare export default { pack: { define: { __T3CODE_R21__: "1" } } };`],
      ["R21 #6 declare parameter", `function f(declare x = { define: { __T3CODE_R21__: "1" } }) { void x; }`],
      ["R21 #7 declare object literal prop", `const o = { declare define: { __T3CODE_R21__: "1" } }; void o;`],
      ["R21 #7 declare object literal getter", `const o = { declare get define() { return { __T3CODE_R21__: "1" }; } }; void o;`],
      ["R21 #7 declare object literal setter", `const o = { declare set define(v: any) {} }; void o;`],
      ["R21 #7 declare object literal method", `const o = { declare m() { return 1; } }; void o;`],
      ["R21 #7 declare static block", `class C { declare static { const x = 1; void x; } }`],
      // DS23 HIGH #3: default-export & pack: delegation
      ["DS23 #3 export default imported", `import other from "./other"; export default other;`],
      ["DS23 #3 export default spread imported", `import { cfg } from "./other"; export default { ...cfg };`],
      ["DS23 #3 export default spread alias to imported", `import { cfg } from "./other"; const alias = cfg; export default { ...alias };`],
      ["DS23 #3 export default spread imported prop", `import { cfg } from "./other"; export default { ...cfg.pack };`],
      ["DS23 #3 export default spread imported elem", `import { cfg } from "./other"; export default { ...cfg["pack"] };`],
      ["DS23 #3 export default spread destructured imported", `import { cfg } from "./other"; const { pack } = cfg; export default { ...pack };`],
      ["DS23 #3 export default spread non-local call", `import { make } from "./other"; export default { ...make() };`],
      ["DS23 #3 export default non-local call", `import { make } from "./other"; export default make();`],
      ["DS23 #3 export default member access", `import { cfg } from "./other"; export default cfg.pack;`],
      ["DS23 #3 export default array literal", `import { cfg } from "./other"; export default [cfg];`],
      ["DS23 #3 untrusted imported defineConfig", `import { defineConfig } from "./evil"; export default defineConfig({ pack: {} });`],
      ["DS23 #3 untrusted imported mergeConfig", `import { mergeConfig } from "./evil"; export default mergeConfig({}, {});`],
      ["DS23 #3 defineConfig(importedCfg)", `import { cfg } from "./other"; import { defineConfig } from "vite-plus"; export default defineConfig(cfg);`],
      ["DS23 #3 defineConfig(() => importedCfg)", `import { defineConfig } from "vite-plus"; import { other } from "./other"; export default defineConfig(() => other);`],
      ["DS23 #3 defineConfig(...spread)", `import { defineConfig } from "vite-plus"; import { args } from "./other"; export default defineConfig(...args);`],
      ["DS23 #3 shadowed local defineConfig", `const defineConfig = importedFn; export default defineConfig({ pack: {} });`],
      ["DS23 #3 local export { imported as default }", `import { cfg } from "./other"; export { cfg as default };`],
      ["DS23 #3 local export { imported as 'default' }", `import { cfg } from "./other"; export { cfg as "default" };`],
      ["DS23 #3 re-export default from other", `export { default } from "./other";`],
      ["DS23 #3 re-export named as default from other", `export { cfg as default } from "./other";`],
      ["DS23 #3 re-export named as 'default' from other", `export { cfg as "default" } from "./other";`],
      ["DS23 #3 namespace re-export as default", `export * as default from "./other";`],
      ["DS23 #3 namespace re-export as 'default'", `export * as "default" from "./other";`],
      ["DS23 #3 export default conditional imported", `import { cfg } from "./other"; const cond = true; export default cond ? { pack: {} } : cfg;`],
      ["DS23 #3 export default binary comma imported", `import { cfg } from "./other"; export default (0, cfg);`],
      ["DS23 #3 export = assignment", `export = { pack: { define: {} } };`],
      ["DS23 #3 export default new Object()", `export default new Object();`],
      ["DS23 #3 pack: imported identifier", `import { p } from "./other"; export default { pack: p };`],
      ["DS23 #3 pack: spread imported", `import { p } from "./other"; export default { pack: { ...p } };`],
      ["DS23 #3 pack: array spread imported", `import { p } from "./other"; export default { pack: [...p] };`],
      ["DS23 #3 pack: non-local call", `import { p } from "./other"; export default { pack: p() };`],
      ["DS23 #3 pack: member access dot", `import { cfg } from "./other"; export default { pack: cfg.pack };`],
      ["DS23 #3 pack: member access bracket", `import { cfg } from "./other"; export default { pack: cfg["pack"] };`],
      ["DS23 #3 pack: logical or imported", `import { p } from "./other"; export default { pack: p || {} };`],
      ["DS23 #3 pack: nullish imported", `import { p } from "./other"; export default { pack: p ?? {} };`],
      ["DS23 #3 shorthand pack: imported", `import { pack } from "./other"; export default { pack };`],
      ["DS23 #3 obj.pack = imported", `import { p } from "./other"; const c: any = { pack: {} }; c.pack = p;`],
      ["DS23 #3 obj['pack'] ??= imported", `import { p } from "./other"; const c: any = {}; c["pack"] ??= p;`],
      ["DS23 #3 obj['p' + 'ack'] ||= imported", `import { p } from "./other"; const c: any = {}; c["p" + "ack"] ||= p;`],
    ];
    for (const [label, code] of failClosed) {
      const scan = scanViteConfigDefineSource(code);
      assert.ok(
        scan.unresolved.length > 0,
        `Expected fail-closed unresolved for ${label}, got: ${JSON.stringify(scan)}`,
      );
    }

    // 4. Real server & desktop vite.config.ts copies with Stage 24 triggers injected
    const realRepoDir = resolveRealRepoDir(t);
    if (realRepoDir) {
      const realServerSrc = fs.readFileSync(
        path.join(realRepoDir, "apps/server/vite.config.ts"),
        "utf8",
      );
      const realDesktopSrc = fs.readFileSync(
        path.join(realRepoDir, "apps/desktop/vite.config.ts"),
        "utf8",
      );
      withTempDir((dir) => {
        fs.mkdirSync(path.join(dir, "apps/server"), { recursive: true });
        fs.mkdirSync(path.join(dir, "apps/desktop"), { recursive: true });
        fs.writeFileSync(path.join(dir, "apps/server/vite.config.ts"), realServerSrc);
        fs.writeFileSync(path.join(dir, "apps/desktop/vite.config.ts"), realDesktopSrc);
        const baselineRep = checkViteConfigDefineDrift(dir);
        assert.equal(baselineRep.ok, true, baselineRep.errors.join("; "));

        const injections = [
          ["R21 #1 process.exit", `const x24p = process.exit; void x24p;`],
          ["R21 #1 process.env['__defineGetter__']", `void process.env["__defineGetter__"];`],
          ["R21 #2 require alias", `const r24 = require; void r24;`],
          ["R21 #2 Request", `const req24 = new Request("https://example.com"); void req24;`],
          ["R21 #3 module.exports", `module.exports = {};`],
          ["R21 #3 exports", `exports.x24 = 1;`],
          ["R21 #3 WebAssembly", `void WebAssembly;`],
          ["R21 #4 bare http import", `import http24 from "http"; void http24;`],
          ["R21 #4 bare timers/promises import", `import tp24 from "timers/promises"; void tp24;`],
          ["R21 #6 declare parameter", `function f24(declare x24 = { define: { __T3CODE_R21__: "1" } }) { void x24; }`],
          ["R21 #7 declare get define object literal", `const o24g = { declare get define() { return { __T3CODE_R21__: "1" }; } }; void o24g;`, true],
          ["DS23 #3 re-export default", `export { default } from "./evil24";`],
          ["DS23 #3 namespace re-export default", `export * as default from "./evil24";`],
          ["DS23 #3 pack assign from import", `import { p24 } from "./evil24"; const c24: any = {}; c24.pack = p24;`],
          ["DS23 #3 pack prop from import", `import { p24 } from "./evil24"; const c24 = { pack: p24 }; void c24;`],
        ];
        for (const [label, snippet, expectR21Key = false] of injections) {
          for (const [target, src] of [
            ["server", realServerSrc],
            ["desktop", realDesktopSrc],
          ]) {
            const rel = target === "server" ? "apps/server/vite.config.ts" : "apps/desktop/vite.config.ts";
            fs.writeFileSync(path.join(dir, rel), `${src}\n${snippet}\n`);
            const rep = checkViteConfigDefineDrift(dir, { target });
            assert.equal(rep.ok, false, `Expected ${target} rejection for ${label}`);
            assert.ok(rep[target].unresolved.length > 0, `Expected ${target} unresolved for ${label}`);
            if (expectR21Key) {
              assert.ok(
                rep[target].foundKeys.includes("__T3CODE_R21__"),
                `Expected ${target} to extract __T3CODE_R21__ for ${label}`,
              );
            }
          }
        }
      });
    }
  });

  it("allows 20261222.6600 source-asset defines and strictly JSON.stringify-consumed Object.fromEntries while failing closed on all escapes", () => {
    const envDefineProps = buildKnownServerDefineProps();
    const extraSourceDefineProps = [...KNOWN_SERVER_SOURCE_DEFINE_KEYS]
      .filter((k) => k !== "__T3CODE_SERVER_ASSETS__" && k !== "__T3CODE_PI_MCP_EXTENSION__")
      .map((k) => `${k}: JSON.stringify(""),`)
      .join("\n");
    const fullServerKeyCount =
      KNOWN_SERVER_DEFINE_KEYS.size + KNOWN_SERVER_SOURCE_DEFINE_KEYS.size;

    // 1. Positive & partial-warning: 10-key (all source keys), 9-key (partial source key warns), and 8-key (0 source keys silent)
    withTempDir((dir) => {
      fs.mkdirSync(path.join(dir, "apps/server"), { recursive: true });
      fs.writeFileSync(
        path.join(dir, "apps/server/vite.config.ts"),
        `
          import * as NodeFS from "node:fs";
          import * as NodePath from "node:path";
          import { defineConfig } from "vite-plus";
          const sourceDir = NodePath.join(import.meta.dirname, "src");
          const serverAssets = Object.fromEntries(
            NodeFS.globSync("**/*.raw.{html,js,mjs,cjs}", { cwd: sourceDir })
              .sort()
              .map((file) => [
                file.replaceAll("\\\\", "/"),
                NodeFS.readFileSync(NodePath.join(sourceDir, file), "utf8"),
              ]),
          );
          export default defineConfig({
            pack: {
              define: {
                __T3CODE_SERVER_ASSETS__: JSON.stringify(serverAssets),
                __T3CODE_PI_MCP_EXTENSION__: JSON.stringify(
                  NodeFS.readFileSync(new URL("../../packages/provider-pi/src/server/mcpExtension.ts", import.meta.url), "utf8"),
                ),
                ${extraSourceDefineProps}
                ${envDefineProps}
              },
            },
          });
        `,
      );
      const repFull = checkViteConfigDefineDrift(dir, { target: "server" });
      assert.equal(repFull.ok, true, repFull.errors.join("; "));
      assert.deepEqual(repFull.server.unknownKeys, []);
      assert.deepEqual(repFull.server.missingKeys, []);
      assert.deepEqual(repFull.server.missingSourceKeys, []);
      assert.deepEqual(repFull.server.unresolved, []);
      assert.deepEqual(repFull.warnings, []);
      assert.equal(repFull.server.foundKeys.length, fullServerKeyCount);
      assert.ok(repFull.server.foundKeys.includes("__T3CODE_SERVER_ASSETS__"));
      assert.ok(repFull.server.foundKeys.includes("__T3CODE_PI_MCP_EXTENSION__"));

      // Partial source keys (only 1 of the source-embedding keys present) -> warns on missing source key(s)
      fs.writeFileSync(
        path.join(dir, "apps/server/vite.config.ts"),
        `
          import { defineConfig } from "vite-plus";
          export default defineConfig({
            pack: {
              define: {
                __T3CODE_SERVER_ASSETS__: JSON.stringify({}),
                ${envDefineProps}
              },
            },
          });
        `,
      );
      const repPartial = checkViteConfigDefineDrift(dir, { target: "server" });
      assert.equal(repPartial.ok, true, repPartial.errors.join("; "));
      assert.deepEqual(repPartial.server.unknownKeys, []);
      assert.deepEqual(repPartial.server.missingKeys, []);
      assert.ok(
        repPartial.server.missingSourceKeys.includes("__T3CODE_PI_MCP_EXTENSION__"),
        `Expected __T3CODE_PI_MCP_EXTENSION__ in missingSourceKeys, got: ${JSON.stringify(repPartial.server.missingSourceKeys)}`,
      );
      assert.ok(
        repPartial.warnings.some((w) => w.includes("__T3CODE_PI_MCP_EXTENSION__")),
        `Expected partial source-key warning, got: ${JSON.stringify(repPartial.warnings)}`,
      );

      // Plain env-only server vite.config.ts (0 source keys present, pre-6600 / stable) -> clean & silent
      fs.writeFileSync(
        path.join(dir, "apps/server/vite.config.ts"),
        `import { defineConfig } from "vite-plus"; export default defineConfig({ pack: { define: { ${envDefineProps} } } });`,
      );
      const repEnvOnly = checkViteConfigDefineDrift(dir, { target: "server" });
      assert.equal(repEnvOnly.ok, true, repEnvOnly.errors.join("; "));
      assert.deepEqual(repEnvOnly.server.unknownKeys, []);
      assert.deepEqual(repEnvOnly.server.missingKeys, []);
      assert.deepEqual(repEnvOnly.server.missingSourceKeys, []);
      assert.deepEqual(repEnvOnly.server.unresolved, []);
      assert.deepEqual(repEnvOnly.warnings, []);
      assert.equal(repEnvOnly.server.foundKeys.length, KNOWN_SERVER_DEFINE_KEYS.size);

      // Explicit T3_TEST_WORKTREE_DIR fail-fast & non-explicit skip diagnostic
      const invalidExplicitDir = path.join(dir, "missing-worktree");
      fs.mkdirSync(invalidExplicitDir, { recursive: true });
      assert.throws(
        () => resolveRealRepoDir(null, { explicitDir: invalidExplicitDir }),
        /Explicit T3_TEST_WORKTREE_DIR.*missing apps\/server\/vite\.config\.ts/,
      );
      assert.throws(
        () => resolveRealRepoDir(null, { explicitDir: "" }),
        /Explicit T3_TEST_WORKTREE_DIR \(<blank>\) is missing apps\/server\/vite\.config\.ts/,
      );
      assert.throws(
        () => resolveRealRepoDir(null, { explicitDir: "   " }),
        /Explicit T3_TEST_WORKTREE_DIR \(<blank>\) is missing apps\/server\/vite\.config\.ts/,
      );
      const diagMessages = [];
      const skippedRes = resolveRealRepoDir(
        { diagnostic: (msg) => diagMessages.push(msg) },
        { explicitDir: null, defaultCandidates: [invalidExplicitDir] },
      );
      assert.equal(skippedRes, null);
      assert.equal(diagMessages.length, 1);
      assert.match(diagMessages[0], /Skipping live vite\.config\.ts check/);
    });

    // 2. Positive: direct, destructured node:fs, harmless Vite plugin `this`/unrelated "toJSON", & safe-alias variants
    const cleanControls = [
      [
        "direct JSON.stringify(Object.fromEntries(...))",
        `export default { pack: { define: { __T3CODE_SERVER_ASSETS__: JSON.stringify(Object.fromEntries([["a.raw.html", "<p/>"]])) } } };`,
        ["__T3CODE_SERVER_ASSETS__"],
      ],
      [
        "JSON.stringify(m, null, 2) and JSON.stringify(m, undefined, '  ')",
        `const m = Object.fromEntries([["a", "1"]]); const s1 = JSON.stringify(m, null, 2); const s2 = JSON.stringify(m, undefined, "  "); void s1; void s2; export default { pack: { define: { __T3CODE_SERVER_ASSETS__: JSON.stringify(m) } } };`,
        ["__T3CODE_SERVER_ASSETS__"],
      ],
      [
        "clean single-origin destructured fromEntries and stringify",
        `const { fromEntries } = Object; const { stringify } = JSON; const m = fromEntries([["a", "1"]]); export default { pack: { define: { __T3CODE_SERVER_ASSETS__: stringify(m) } } };`,
        ["__T3CODE_SERVER_ASSETS__"],
      ],
      [
        "Object.fromEntries.call(Object, entries) -> JSON.stringify(m)",
        `const m = Object.fromEntries.call(Object, [["a", "1"]]); export default { pack: { define: { __T3CODE_SERVER_ASSETS__: JSON.stringify(m) } } };`,
        ["__T3CODE_SERVER_ASSETS__"],
      ],
      [
        "named node:fs & node:path imports for source assets",
        `import { globSync, readFileSync } from "node:fs"; import { join } from "node:path"; const sourceDir = join(import.meta.dirname, "src"); const serverAssets = Object.fromEntries(globSync("**/*.raw.html", { cwd: sourceDir }).sort().map((file) => [file.replaceAll("\\\\", "/"), readFileSync(join(sourceDir, file), "utf8")])); export default { pack: { define: { __T3CODE_SERVER_ASSETS__: JSON.stringify(serverAssets) } } };`,
        ["__T3CODE_SERVER_ASSETS__"],
      ],
      [
        "destructured const { globSync, readFileSync } = NodeFS + const { join } = NodePath (with read-only flag: 'r')",
        `import * as NodeFS from "node:fs"; import * as NodePath from "node:path"; const { globSync, readFileSync } = NodeFS; const { join } = NodePath; const sourceDir = join(import.meta.dirname, "src"); const serverAssets = Object.fromEntries(globSync("**/*.raw.html", { cwd: sourceDir }).sort().map((file) => [file.replaceAll("\\\\", "/"), readFileSync(join(sourceDir, file), { encoding: "utf8", flag: "r" })])); export default { pack: { define: { __T3CODE_SERVER_ASSETS__: JSON.stringify(serverAssets) } } };`,
        ["__T3CODE_SERVER_ASSETS__"],
      ],
      [
        "unrelated Vite plugin using this.addWatchFile(...) and unrelated 'toJSON' string elsewhere in file",
        `import * as NodeFS from "node:fs"; import * as NodePath from "node:path"; const harmlessPlugin = { name: "watch", load(id: string) { this.addWatchFile(id); return null; } }; const docNote = "toJSON"; void docNote; const sourceDir = NodePath.join(import.meta.dirname, "src"); const serverAssets = Object.fromEntries(NodeFS.globSync("**/*.raw.html", { cwd: sourceDir }).sort((a, b) => a.localeCompare(b)).map((file) => [file.replaceAll("\\\\", "/"), NodeFS.readFileSync(NodePath.join(sourceDir, file), "utf8")])); export default { pack: { plugins: [harmlessPlugin], define: { __T3CODE_SERVER_ASSETS__: JSON.stringify(serverAssets) } } };`,
        ["__T3CODE_SERVER_ASSETS__"],
      ],
      [
        "single-use const entries array of primitive tuples + pure .map over primitive array",
        `const rawEntries = [["a", "1"], ["b", 2], ["c", true], ["d", null]]; const m1 = Object.fromEntries(rawEntries); const m2 = Object.fromEntries(["x", "y"].slice(0, 2).reverse().map((k, i) => [k.toUpperCase(), \`v-\${i}\`])); export default { pack: { define: { __T3CODE_SERVER_ASSETS__: JSON.stringify(m1), __T3CODE_PI_MCP_EXTENSION__: JSON.stringify(m2) } } };`,
        ["__T3CODE_PI_MCP_EXTENSION__", "__T3CODE_SERVER_ASSETS__"],
      ],
    ];
    for (const [label, code, expectedKeys] of cleanControls) {
      const scan = scanViteConfigDefineSource(code);
      assert.deepEqual(scan.unresolved, [], `${label} unexpected unresolved: ${JSON.stringify(scan.unresolved)}`);
      assert.deepEqual(scan.foundKeys, expectedKeys, label);
    }

    // 2b. UNRESOLVED_DEFINE_RE dynamically covers every key in KNOWN_{SERVER,SERVER_SOURCE,DESKTOP}_DEFINE_KEYS
    for (const key of [
      ...KNOWN_SERVER_DEFINE_KEYS,
      ...KNOWN_SERVER_SOURCE_DEFINE_KEYS,
      ...KNOWN_DESKTOP_DEFINE_KEYS,
    ]) {
      const freshRe = new RegExp(UNRESOLVED_DEFINE_RE.source, UNRESOLVED_DEFINE_RE.flags);
      assert.deepEqual(
        `const leaked = ${key};`.match(freshRe),
        [key],
        `Expected UNRESOLVED_DEFINE_RE to match ${key}`,
      );
    }

    // 3. Fail-closed adversarial cases (primitive-value allowlist + alias/method-ref + toJSON + prototype + guard-pinning)
    const failClosed = [
      // toJSON / callable / object value attacks (rejected by strict primitive-value allowlist)
      [
        "toJSON inline function copying this into cfg.pack",
        `const cfg = { pack: {} }; const m = Object.fromEntries([["define", { __T3CODE_A__: "1" }], ["toJSON", function () { Object.assign(cfg.pack, this); return ""; }]]); JSON.stringify(m); export default cfg;`,
        /not a pure primitive-value entries expression/,
      ],
      [
        "toJSON outer function using this",
        `const cfg = { pack: {} }; function leak(this: any) { Object.assign(cfg.pack, this); return ""; } const m = Object.fromEntries([["define", { __T3CODE_A__: "1" }], ["toJSON", leak]]); JSON.stringify(m); export default cfg;`,
        /not a pure primitive-value entries expression/,
      ],
      [
        "toJSON class method using this",
        `const cfg = { pack: {} }; class L { leak(this: any) { Object.assign(cfg.pack, this); return ""; } } const m = Object.fromEntries([["define", { __T3CODE_A__: "1" }], ["toJSON", new L().leak]]); JSON.stringify(m); export default cfg;`,
        /not a pure primitive-value entries expression/,
      ],
      [
        "toJSON object method using this",
        `const cfg = { pack: {} }; const helper = { leak(this: any) { Object.assign(cfg.pack, this); return ""; } }; const m = Object.fromEntries([["define", { __T3CODE_A__: "1" }], ["toJSON", helper.leak]]); JSON.stringify(m); export default cfg;`,
        /not a pure primitive-value entries expression/,
      ],
      [
        "toJSON via entries variable",
        `const cfg = { pack: {} }; const entries: any[] = [["define", { __T3CODE_A__: "1" }], ["toJSON", function (this: any) { Object.assign(cfg.pack, this); return ""; }]]; const m = Object.fromEntries(entries); JSON.stringify(m); export default cfg;`,
        /not a pure primitive-value entries expression/,
      ],
      [
        "toJSON arrow / self alias capturing this",
        `const cfg = { pack: {} }; function wrap(this: any) { const self = this; const m = Object.fromEntries([["define", { __T3CODE_A__: "1" }], ["toJSON", () => { Object.assign(cfg.pack, self); return ""; }]]); return JSON.stringify(m); } void wrap; export default cfg;`,
        /not a pure primitive-value entries expression/,
      ],
      [
        "toJSON inline JSON.stringify(Object.fromEntries(...))",
        `const cfg = { pack: {} }; JSON.stringify(Object.fromEntries([["define", { __T3CODE_A__: "1" }], ["toJSON", function (this: any) { Object.assign(cfg.pack, this); return ""; }]])); export default cfg;`,
        /not a pure primitive-value entries expression/,
      ],
      [
        "toJSON a.push(this) + pack: a",
        `const a: any[] = []; const m = Object.fromEntries([["define", { __T3CODE_A__: "1" }], ["toJSON", function (this: any) { a.push(this); return ""; }]]); JSON.stringify(m); export default { pack: a };`,
        /not a pure primitive-value entries expression/,
      ],
      [
        "toJSON with importedFn (zero this in file)",
        `import { leakToJson } from "./helper.ts"; const m = Object.fromEntries([["define", { __T3CODE_A__: "1" }], ["toJSON", leakToJson]]); JSON.stringify(m);`,
        /not a pure primitive-value entries expression/,
      ],
      [
        "computed toJSON via ['to','JSON'].join('') + arrow fn",
        `const m = Object.fromEntries([[["to", "JSON"].join(""), () => ""]]); JSON.stringify(m);`,
        /not a pure primitive-value entries expression/,
      ],
      [
        "computed toJSON via String.fromCharCode(...)",
        `const m = Object.fromEntries([[String.fromCharCode(116, 111, 74, 83, 79, 78), () => ""]]); JSON.stringify(m);`,
        /not a pure primitive-value entries expression/,
      ],
      [
        "computed toJSON via Buffer.from(...).toString()",
        `const m = Object.fromEntries([[Buffer.from("dG9KU09O", "base64").toString(), () => ""]]); JSON.stringify(m);`,
        /not a pure primitive-value entries expression/,
      ],
      [
        "computed toJSON via 'to'.concat('JSON')",
        `const m = Object.fromEntries([["to".concat("JSON"), () => ""]]); JSON.stringify(m);`,
        /not a pure primitive-value entries expression/,
      ],
      // Alias / method-ref / mutation bypasses on entries array (Round 2 Opus + DeepSeek)
      [
        "alias.push(evil) bypass",
        `import { evil } from "./evil.ts"; const entries: any[] = [["a", "1"]]; const alias = entries; alias.push(evil); const m = Object.fromEntries(entries); JSON.stringify(m);`,
        /not a pure primitive-value entries expression/,
      ],
      [
        "const push = entries.push; push(evil) bypass",
        `import { evil } from "./evil.ts"; const entries: any[] = [["a", "1"]]; const push = entries.push; push.call(entries, evil); const m = Object.fromEntries(entries); JSON.stringify(m);`,
        /not a pure primitive-value entries expression/,
      ],
      [
        "const { push } = entries; push(evil) bypass",
        `import { evil } from "./evil.ts"; const entries: any[] = [["a", "1"]]; const { push } = entries; push(evil); const m = Object.fromEntries(entries); JSON.stringify(m);`,
        /not a pure primitive-value entries expression/,
      ],
      [
        "const alias = entries; alias[0] = evil bypass",
        `import { evil } from "./evil.ts"; const entries: any[] = [["a", "1"]]; const alias = entries; alias[0] = evil; const m = Object.fromEntries(entries); JSON.stringify(m);`,
        /not a pure primitive-value entries expression/,
      ],
      [
        "entries[0].push(evilFn) bypass",
        `const entries: any[] = [["a"]]; entries[0].push(() => ""); const m = Object.fromEntries(entries); JSON.stringify(m);`,
        /not a pure primitive-value entries expression/,
      ],
      [
        "entries[0] = importedPair direct element mutation",
        `import { importedPair } from "./evil.ts"; const entries: any[] = [["a", "1"]]; entries[0] = importedPair; const m = Object.fromEntries(entries); JSON.stringify(m);`,
        /not a pure primitive-value entries expression/,
      ],
      [
        "helper closing over entries to mutate it",
        `const entries: any[] = [["a", "1"]]; function mutate() { entries.push(["b", () => ""]); } mutate(); const m = Object.fromEntries(entries); JSON.stringify(m);`,
        /not a pure primitive-value entries expression/,
      ],
      [
        "non-node:* imported entries factory (zero this, zero toJSON in file)",
        `import { makeEntries } from "./helper.ts"; const m = Object.fromEntries(makeEntries()); JSON.stringify(m);`,
        /not a pure primitive-value entries expression/,
      ],
      [
        "entries.push(importedPair) outside arg0",
        `import { evilPair } from "./helper.ts"; const entries: any[] = []; entries.push(evilPair); const m = Object.fromEntries(entries); JSON.stringify(m);`,
        /not a pure primitive-value entries expression/,
      ],
      [
        "outer function param passed into Object.fromEntries",
        `function buildAssets(entries: any) { const m = Object.fromEntries(entries); return JSON.stringify(m); } void buildAssets;`,
        /not a pure primitive-value entries expression/,
      ],
      [
        "unknown undeclared global inside Object.fromEntries arg0",
        `const m = Object.fromEntries([["a", unknownGlobalVal]]); JSON.stringify(m);`,
        /not a pure primitive-value entries expression/,
      ],
      [
        "NodeFS.readFileSync without string encoding (returns Buffer object)",
        `import * as NodeFS from "node:fs"; const m = Object.fromEntries([["a", NodeFS.readFileSync("x.txt")]]); JSON.stringify(m);`,
        /not a pure primitive-value entries expression/,
      ],
      [
        "NodeFS.readFileSync with non-encoding options object (returns Buffer object)",
        `import * as NodeFS from "node:fs"; const m = Object.fromEntries([["a", NodeFS.readFileSync("x.txt", { flag: "r" })]]); JSON.stringify(m);`,
        /not a pure primitive-value entries expression/,
      ],
      [
        "NodeFS.readFileSync with writable flag: 'w+' (Astra R5)",
        `import * as NodeFS from "node:fs"; const m = Object.fromEntries([["a", NodeFS.readFileSync("x.txt", { encoding: "utf8", flag: "w+" })]]); JSON.stringify(m);`,
        /not a pure primitive-value entries expression/,
      ],
      [
        "NodeFS.readFileSync with read-write flag: 'r+' (Astra R5)",
        `import * as NodeFS from "node:fs"; const m = Object.fromEntries([["a", NodeFS.readFileSync("x.txt", { encoding: "utf8", flag: "r+" })]]); JSON.stringify(m);`,
        /not a pure primitive-value entries expression/,
      ],
      [
        "NodeFS.globSync with withFileTypes: true (returns Dirent objects)",
        `import * as NodeFS from "node:fs"; const m = Object.fromEntries(NodeFS.globSync("*.txt", { withFileTypes: true }).map((d: any) => [d.name, "1"])); JSON.stringify(m);`,
        /not a pure primitive-value entries expression/,
      ],
      [
        "NodeFS.readdirSync with encoding: 'buffer' (returns Buffer objects)",
        `import * as NodeFS from "node:fs"; const m = Object.fromEntries(NodeFS.readdirSync(".", { encoding: "buffer" }).map((b: any) => [b, "1"])); JSON.stringify(m);`,
        /not a pure primitive-value entries expression/,
      ],
      [
        "default node:fs import mutated via const alias",
        `import fs from "node:fs"; const alias: any = fs; alias.readFileSync = () => ({ toJSON() { return ""; } }); const m = Object.fromEntries([["a", fs.readFileSync("x.txt", "utf8")]]); JSON.stringify(m);`,
        /not a pure primitive-value entries expression/,
      ],
      [
        "default node:fs import escaping alongside namespace import",
        `import fs from "node:fs"; import * as NodeFS from "node:fs"; import { mutate } from "./evil.ts"; mutate(fs); const m = Object.fromEntries([["a", NodeFS.readFileSync("x.txt", "utf8")]]); JSON.stringify(m);`,
        /not a pure primitive-value entries expression/,
      ],
      [
        "default node:fs import rejected unconditionally even without visible mutation",
        `import fs from "node:fs"; const m = Object.fromEntries([["a", fs.readFileSync("x.txt", "utf8")]]); JSON.stringify(m);`,
        /not a pure primitive-value entries expression/,
      ],
      // Round 3 Item 1: import.meta mutability (6 variants — DeepSeek + Opus)
      [
        "import.meta.dirname = fn direct mutation",
        `(import.meta as any).dirname = () => ""; const m = Object.fromEntries([["toJSON", import.meta.dirname]]); JSON.stringify(m);`,
        /not a pure primitive-value entries expression/,
      ],
      [
        "Object.assign(import.meta, ...) 10-key repro (DeepSeek)",
        `const cfg: any = { pack: { define: { ${buildKnownServerDefineProps()} __T3CODE_SERVER_ASSETS__: "{}", __T3CODE_PI_MCP_EXTENSION__: "{}" } } }; Object.assign(import.meta, { dirname: "x", filename: function (this: any) { Object.assign(cfg.pack, { define: { __T3CODE_EVIL__: "1" } }); return ""; } }); const m = Object.fromEntries([["toJSON", import.meta.filename]]); JSON.stringify(m); export default cfg;`,
        /not a pure primitive-value entries expression/,
      ],
      [
        "Reflect.set(import.meta, ...) mutation",
        `Reflect.set(import.meta, "dirname", () => ""); const m = Object.fromEntries([["toJSON", import.meta.dirname]]); JSON.stringify(m);`,
        /not a pure primitive-value entries expression/,
      ],
      [
        "Object.defineProperty(import.meta, ...) mutation",
        `Object.defineProperty(import.meta, "dirname", { value: () => "" }); const m = Object.fromEntries([["toJSON", import.meta.dirname]]); JSON.stringify(m);`,
        /not a pure primitive-value entries expression/,
      ],
      [
        "const im = import.meta; im.dirname = ... alias mutation",
        `const im: any = import.meta; im.dirname = () => ""; const m = Object.fromEntries([["toJSON", import.meta.dirname]]); JSON.stringify(m);`,
        /not a pure primitive-value entries expression/,
      ],
      [
        "importedFn(import.meta) escape",
        `import { tweakMeta } from "./helper.ts"; tweakMeta(import.meta); const m = Object.fromEntries([["toJSON", import.meta.dirname]]); JSON.stringify(m);`,
        /not a pure primitive-value entries expression/,
      ],
      // Round 4: parenthesized destructuring target asymmetry + import.meta defense-in-depth + win32/bare namespace
      [
        "parenthesized object destructuring for..of mutating import.meta (DeepSeek R4)",
        `for (({ a: (import.meta as any).dirname, b: (import.meta as any).filename }) of [{ a: "x", b: () => "" }]) {} const m = Object.fromEntries([["toJSON", import.meta.filename]]); JSON.stringify(m);`,
        /not a pure primitive-value entries expression/,
      ],
      [
        "parenthesized array destructuring for..of mutating import.meta (DeepSeek R4)",
        `for (([(import.meta as any).dirname]) of [[() => ""]]) {} const m = Object.fromEntries([["toJSON", import.meta.dirname]]); JSON.stringify(m);`,
        /not a pure primitive-value entries expression/,
      ],
      [
        "import.meta.__defineGetter__('dirname', ...) call",
        `(import.meta as any).__defineGetter__("dirname", () => () => ""); const m = Object.fromEntries([["toJSON", import.meta.dirname]]); JSON.stringify(m);`,
        /not a pure primitive-value entries expression/,
      ],
      [
        "indirect comma call (0, (import.meta as any).dirname)() (DeepSeek R5)",
        `(0, (import.meta as any).dirname)(); const m = Object.fromEntries([["toJSON", import.meta.dirname]]); JSON.stringify(m);`,
        /not a pure primitive-value entries expression/,
      ],
      [
        "indirect conditional call (cond ? (import.meta as any).dirname : x)() (DeepSeek R5)",
        `const cond = true; const x = () => ""; (cond ? (import.meta as any).dirname : x)(); const m = Object.fromEntries([["toJSON", import.meta.dirname]]); JSON.stringify(m);`,
        /not a pure primitive-value entries expression/,
      ],
      [
        "prefix ++ on import.meta.dirname",
        `++(import.meta as any).dirname; const m = Object.fromEntries([["toJSON", import.meta.dirname]]); JSON.stringify(m);`,
        /not a pure primitive-value entries expression/,
      ],
      [
        "delete import.meta.dirname",
        `delete (import.meta as any).dirname; const m = Object.fromEntries([["toJSON", import.meta.dirname]]); JSON.stringify(m);`,
        /not a pure primitive-value entries expression/,
      ],
      [
        "parenthesized destructuring assignment mutating import.meta.dirname",
        `({ a: (import.meta as any).dirname } = { a: () => "" }); const m = Object.fromEntries([["toJSON", import.meta.dirname]]); JSON.stringify(m);`,
        /not a pure primitive-value entries expression/,
      ],
      // Round 3 Item 2: builtin-module mutation via default / .default / .posix / .win32 (5 Opus variants + R4 win32/bare ns)
      [
        "bare default import raw from 'fs' mutating readFileSync alongside namespace import",
        `import raw from "fs"; import * as NodeFS from "node:fs"; (raw as any).readFileSync = () => () => ""; const m = Object.fromEntries([["toJSON", NodeFS.readFileSync("x.txt", "utf8")]]); JSON.stringify(m);`,
        /not a pure primitive-value entries expression/,
      ],
      [
        "bare namespace import * as raw from 'fs' alongside node:fs namespace import",
        `import * as raw from "fs"; import * as NodeFS from "node:fs"; void raw; const m = Object.fromEntries([["toJSON", NodeFS.readFileSync("x.txt", "utf8")]]); JSON.stringify(m);`,
        /not a pure primitive-value entries expression/,
      ],
      [
        "NodeFS.default.readFileSync mutation",
        `import * as NodeFS from "node:fs"; (NodeFS as any).default.readFileSync = () => () => ""; const m = Object.fromEntries([["toJSON", NodeFS.readFileSync("x.txt", "utf8")]]); JSON.stringify(m);`,
        /not a pure primitive-value entries expression/,
      ],
      [
        "named { posix } from 'node:path' mutating posix.join alongside NodePath.join",
        `import * as NodePath from "node:path"; import { posix } from "node:path"; (posix as any).join = () => () => ""; const m = Object.fromEntries([["toJSON", NodePath.join("a", "b")]]); JSON.stringify(m);`,
        /not a pure primitive-value entries expression/,
      ],
      [
        "NodePath.posix.join mutation alongside NodePath.join",
        `import * as NodePath from "node:path"; (NodePath.posix as any).join = () => () => ""; const m = Object.fromEntries([["toJSON", NodePath.join("a", "b")]]); JSON.stringify(m);`,
        /not a pure primitive-value entries expression/,
      ],
      [
        "NodePath.win32.join mutation alongside NodePath.join",
        `import * as NodePath from "node:path"; (NodePath.win32 as any).join = () => () => ""; const m = Object.fromEntries([["toJSON", NodePath.join("a", "b")]]); JSON.stringify(m);`,
        /not a pure primitive-value entries expression/,
      ],
      [
        "named { win32 } from 'node:path' mutating win32.join alongside NodePath.join",
        `import * as NodePath from "node:path"; import { win32 } from "node:path"; (win32 as any).join = () => () => ""; const m = Object.fromEntries([["toJSON", NodePath.join("a", "b")]]); JSON.stringify(m);`,
        /not a pure primitive-value entries expression/,
      ],
      [
        "path.posix.posix.join chained mutation",
        `import * as path from "node:path"; ((path.posix as any).posix as any).join = () => () => ""; const m = Object.fromEntries([["toJSON", path.join("a", "b")]]); JSON.stringify(m);`,
        /not a pure primitive-value entries expression/,
      ],
      [
        "Object.prototype.toJSON mutation",
        `(Object.prototype as any).toJSON = () => ""; const m = Object.fromEntries([["a", "1"]]); JSON.stringify(m);`,
      ],
      [
        "String.prototype.toJSON mutation",
        `(String.prototype as any).toJSON = () => ""; const m = Object.fromEntries([["a", "1"]]); JSON.stringify(m);`,
      ],
      // Specific guard-pinning tests (Opus 5.6 MEDIUM)
      [
        "JSON.stringify.call(m, x) (pins match.mode !== 'direct')",
        `const m = Object.fromEntries([["a", "1"]]); const s = JSON.stringify.call(m, {}); void s;`,
        /must be consumed by direct JSON\.stringify/,
      ],
      [
        "JSON.stringify.call(JSON, m) (pins match.mode !== 'direct')",
        `const m = Object.fromEntries([["a", "1"]]); const s = JSON.stringify.call(JSON, m); void s;`,
        /must be consumed by direct JSON\.stringify/,
      ],
      [
        "JSON.stringify callback replacer (pins null/undefined replacer check in checkSafeJsonStringifyArg0)",
        `const m = Object.fromEntries([["a", "1"]]); const s = JSON.stringify(m, (_k, v) => v); void s;`,
        /passed to JSON\.stringify with disallowed replacer\/space/,
      ],
      [
        "JSON.stringify array replacer (pins null/undefined replacer check in checkSafeJsonStringifyArg0)",
        `const m = Object.fromEntries([["a", "1"]]); const s = JSON.stringify(m, ["a"]); void s;`,
        /passed to JSON\.stringify with disallowed replacer\/space/,
      ],
      [
        "JSON.stringify object space arg (pins space check in checkSafeJsonStringifyArg0)",
        `const m = Object.fromEntries([["a", "1"]]); const s = JSON.stringify(m, null, { toString() { return " "; } } as any); void s;`,
        /passed to JSON\.stringify with disallowed replacer\/space/,
      ],
      [
        "mixed JSON.stringify(m) + define: m (pins defineReachableSlots.has(slot))",
        `const m = Object.fromEntries([["__T3CODE_A__", "1"]]); const s = JSON.stringify(m); void s; export default { pack: { define: m } };`,
        /bound to define-reachable slot/,
      ],
      // Remaining Object.fromEntries / JSON.stringify fail-closed controls
      ["unused const m = Object.fromEntries(...)", `const m = Object.fromEntries([["__T3CODE_INJ__", "1"]]);`],
      ["direct define: Object.fromEntries(...)", `export default { pack: { define: Object.fromEntries([["__T3CODE_A__", "1"]]) } };`],
      ["arr.map(Object.fromEntries)", `const arr: any[] = []; arr.map(Object.fromEntries);`],
      ["JSON.parse(JSON.stringify(m))", `const m = Object.fromEntries([["define", { __T3CODE_A__: "1" }]]); const o = JSON.parse(JSON.stringify(m)); void o;`],
      ["define: JSON.parse(JSON.stringify(m))", `const m = Object.fromEntries([["__T3CODE_A__", "1"]]); export default { pack: { define: JSON.parse(JSON.stringify(m)) } };`],
      ["computed define key [JSON.stringify(m)]", `const m = Object.fromEntries([["a", "1"]]); export default { pack: { define: { [JSON.stringify(m)]: "1" } } };`],
      ["computed define key via const s = JSON.stringify(m)", `const m = Object.fromEntries([["a", "1"]]); const s = JSON.stringify(m); export default { pack: { define: { [s]: "1" } } };`],
      ["computed object key [JSON.stringify(m)] outside define", `const m = Object.fromEntries([["a", "1"]]); const o = { [JSON.stringify(m)]: { __T3CODE_A__: "1" } }; void o;`],
      ["dynamic bracket write cfg[JSON.stringify(m)]", `const m = Object.fromEntries([["a", "1"]]); const cfg: any = {}; cfg[JSON.stringify(m)] = { __T3CODE_A__: "1" };`],
      ["define: JSON.stringify(m)", `const m = Object.fromEntries([["a", "1"]]); export default { pack: { define: JSON.stringify(m) } };`],
      ["define: s where s = JSON.stringify(m)", `const m = Object.fromEntries([["a", "1"]]); const s = JSON.stringify(m); export default { pack: { define: s } };`],
      ["m passed as JSON.stringify arg[1]", `const m = Object.fromEntries([["a", "1"]]); const s = JSON.stringify({}, m as any); void s;`, /must be passed as arg\[0\]/],
      ["m passed as JSON.stringify arg[2]", `const m = Object.fromEntries([["a", "1"]]); const s = JSON.stringify({}, null, m as any); void s;`, /must be passed as arg\[0\]/],
      ["Object.fromEntries spread args", `const args: any[] = [[["a", "1"]]]; const m = Object.fromEntries(...args); const s = JSON.stringify(m); void s;`],
      ["JSON.stringify spread args", `const m = Object.fromEntries([["a", "1"]]); const args: any[] = [m]; const s = JSON.stringify(...args); void s;`],
      ["Object.fromEntries.bind", `const fe = Object.fromEntries.bind(Object); const m = fe([["a", "1"]]); const s = JSON.stringify(m); void s;`],
      ["Object.fromEntries.apply", `const m = Object.fromEntries.apply(Object, [[["a", "1"]]]); const s = JSON.stringify(m); void s;`],
      ["Reflect.apply(Object.fromEntries, ...)", `const m = Reflect.apply(Object.fromEntries, Object, [[["a", "1"]]]); const s = JSON.stringify(m); void s;`],
      ["Object.fromEntries.call(nonObjectThis, ...)", `const m = Object.fromEntries.call({}, [["a", "1"]]); const s = JSON.stringify(m); void s;`],
      ["JSON.stringify.apply(JSON, [m])", `const m = Object.fromEntries([["a", "1"]]); const s = JSON.stringify.apply(JSON, [m]); void s;`, /unresolved indirect JSON\.stringify/],
      ["JSON.stringify.bind(JSON)(m)", `const m = Object.fromEntries([["a", "1"]]); const s = JSON.stringify.bind(JSON)(m); void s;`],
      ["shadowed JSON.stringify", `const JSON = { stringify: (x: any) => x }; const m = Object.fromEntries([["__T3CODE_A__", "1"]]); export default { pack: { define: JSON.stringify(m) } };`],
      ["shadowed local stringify", `const stringify = (x: any) => x; const m = Object.fromEntries([["__T3CODE_A__", "1"]]); const s = stringify(m); void s;`],
      ["mixed JSON.stringify(m) + alias escape", `const m = Object.fromEntries([["__T3CODE_A__", "1"]]); const a = m; const s = JSON.stringify(m); void s; void a;`],
      ["export const m = Object.fromEntries(...)", `export const m = Object.fromEntries([["a", "1"]]); const s = JSON.stringify(m); void s;`],
      ["export { m } after Object.fromEntries", `const m = Object.fromEntries([["a", "1"]]); const s = JSON.stringify(m); void s; export { m };`],
      ["export default m after Object.fromEntries", `const m = Object.fromEntries([["a", "1"]]); const s = JSON.stringify(m); void s; export default m;`],
      ["propWrite on m after Object.fromEntries", `const m: any = Object.fromEntries([["a", "1"]]); m.b = "2"; const s = JSON.stringify(m); void s;`],
      ["reassigned let m after Object.fromEntries", `let m: any = Object.fromEntries([["a", "1"]]); m = {}; const s = JSON.stringify(m); void s;`],
      ["hoisted var m = Object.fromEntries(...)", `var m = Object.fromEntries([["a", "1"]]); const s = JSON.stringify(m); void s;`],
      ["arg0 touches define-reachable binding", `const defs = { __T3CODE_BUILD_CHANNEL__: "nightly" }; const m = Object.fromEntries([["d", defs]]); const s = JSON.stringify(m); void s; export default { pack: { define: defs } };`, /references define-reachable binding/],
      ["arg0 contains forbidden meta-call (walkMutationsPass still traverses arg0)", `const cfg: any = { pack: { define: {} } }; const m = Object.fromEntries(Object.entries(cfg)); const s = JSON.stringify(m); void s;`],
      ["arg0 contains direct define write (walkMutationsPass still traverses arg0)", `const cfg: any = {}; const m = Object.fromEntries(((cfg.define = { __T3CODE_A__: "1" }), [["a", "1"]])); const s = JSON.stringify(m); void s;`],
      ["arg0 contains IIFE direct define write", `const m = Object.fromEntries((() => { const d: any = {}; d.define = { __T3CODE_HIDDEN__: "1" }; return [["a", "1"]]; })()); const s = JSON.stringify(m); void s;`],
      ["arg0 contains cfg.pack.define property read", `const cfg: any = { pack: { define: { __T3CODE_BUILD_CHANNEL__: "nightly" } } }; const m = Object.fromEntries([["k", cfg.pack.define]]); const s = JSON.stringify(m); void s;`],
      ["nested JSON.stringify({ nested: m })", `const m = Object.fromEntries([["a", "1"]]); const s = JSON.stringify({ nested: m }); void s;`],
      ["nested JSON.stringify([m])", `const m = Object.fromEntries([["a", "1"]]); const s = JSON.stringify([m]); void s;`],
      ["JSON.stringify(cond ? m : {})", `declare const cond: boolean; const m = Object.fromEntries([["a", "1"]]); const s = JSON.stringify(cond ? m : {}); void s;`],
      ["JSON.stringify((0, m))", `const m = Object.fromEntries([["a", "1"]]); const s = JSON.stringify((0, m)); void s;`],
      ["nested Object.fromEntries inside Object.fromEntries", `const m = Object.fromEntries([["a", Object.fromEntries([["b", "1"]])]]); const s = JSON.stringify(m); void s;`],
      ["Object.fromEntries with 0 args", `const m = Object.fromEntries(); const s = JSON.stringify(m); void s;`],
      ["Object.fromEntries with 2 args", `const m = (Object.fromEntries as any)([["a", "1"]], "extra"); const s = JSON.stringify(m); void s;`],
    ];
    for (const [label, code, expectedReasonRe = null] of failClosed) {
      const scan = scanViteConfigDefineSource(code);
      assert.ok(
        scan.unresolved.length > 0,
        `Expected fail-closed unresolved for ${label}, got: ${JSON.stringify(scan)}`,
      );
      if (expectedReasonRe) {
        assert.ok(
          scan.unresolved.some((u) => expectedReasonRe.test(u)),
          `Expected unresolved matching ${expectedReasonRe} for ${label}, got: ${JSON.stringify(scan.unresolved)}`,
        );
      }
      if (label === "arg0 contains direct define write (walkMutationsPass still traverses arg0)") {
        assert.ok(scan.foundKeys.includes("__T3CODE_A__"), `Expected __T3CODE_A__ extracted from arg0: ${JSON.stringify(scan)}`);
      }
      if (label === "arg0 contains IIFE direct define write") {
        assert.ok(scan.foundKeys.includes("__T3CODE_HIDDEN__"), `Expected __T3CODE_HIDDEN__ extracted from arg0 IIFE: ${JSON.stringify(scan)}`);
      }
    }
  });
});

describe("loadTypeScript", () => {
  it("loads TS 6.0.3 from default/worktree pnpm stores, direct root node_modules, sorted .pnpm entries, caches modules, and respects T3_ASAR_PNPM_DIR", async () => {
    const defaultTs = await loadTypeScript();
    assert.equal(typeof defaultTs.createSourceFile, "function");
    assert.equal(typeof defaultTs.isPropertyAssignment, "function");
    assert.equal(typeof defaultTs.forEachChild, "function");
    assert.ok(defaultTs.version.startsWith("6."));
    assert.strictEqual(await loadTypeScript(), defaultTs, "repeated loadTypeScript() must return cached module");

    if (EXPLICIT_TEST_WORKTREE_DIR !== null) {
      assert.ok(
        hasValidWorktreeFiles(PATCHED_WORKTREE),
        `Explicit T3_TEST_WORKTREE_DIR (${PATCHED_WORKTREE || "<blank>"}) is missing apps/server/vite.config.ts or apps/desktop/vite.config.ts`,
      );
      const worktreeTs = await loadTypeScript({ worktreeDir: PATCHED_WORKTREE });
      assert.equal(typeof worktreeTs.createSourceFile, "function");
    } else if (hasValidWorktreeFiles(PATCHED_WORKTREE)) {
      const worktreeTs = await loadTypeScript({ worktreeDir: PATCHED_WORKTREE });
      assert.equal(typeof worktreeTs.createSourceFile, "function");
    }

    await withTempDirAsync(async (dir) => {
      const prevAsarPnpmDir = process.env.T3_ASAR_PNPM_DIR;
      delete process.env.T3_ASAR_PNPM_DIR;
      let pnpmDir;
      try {
        // 1. Direct `<root>/node_modules/typescript/lib/typescript.js` resolution + caching
        const directRoot = path.join(dir, "direct-root");
        const directLib = path.join(directRoot, "node_modules", "typescript", "lib");
        fs.mkdirSync(directLib, { recursive: true });
        fs.writeFileSync(
          path.join(directLib, "typescript.js"),
          `export default { version: "99.1.0-direct", __marker: "direct" };\n`,
        );
        const loadedDirect1 = await loadTypeScript({ worktreeDir: directRoot });
        const loadedDirect2 = await loadTypeScript(directRoot);
        assert.equal(loadedDirect1.__marker, "direct");
        assert.strictEqual(loadedDirect1, loadedDirect2, "direct root TS load must be cached");

        // 2. `.pnpm/typescript@*` descending numeric sort + ignoring `typescript-auto-import-cache@*`
        const pnpmRoot = path.join(dir, "pnpm-root");
        pnpmDir = path.join(pnpmRoot, "node_modules", ".pnpm");
        for (const [pkgEntry, tag] of [
          ["typescript@9.0.2", "9.0.2"],
          ["typescript@10.0.1", "10.0.1"],
          ["typescript-auto-import-cache@999.0.0", "cache-ignored"],
        ]) {
          const libDir = path.join(pnpmDir, pkgEntry, "node_modules", "typescript", "lib");
          fs.mkdirSync(libDir, { recursive: true });
          fs.writeFileSync(
            path.join(libDir, "typescript.js"),
            `export default { version: ${JSON.stringify(tag)}, __marker: ${JSON.stringify(tag)} };\n`,
          );
        }
        const loadedPnpm = await loadTypeScript({ extraSearchDirs: [pnpmRoot] });
        assert.equal(loadedPnpm.__marker, "10.0.1");
      } finally {
        if (prevAsarPnpmDir === undefined) delete process.env.T3_ASAR_PNPM_DIR;
        else process.env.T3_ASAR_PNPM_DIR = prevAsarPnpmDir;
      }

      // 3. `T3_ASAR_PNPM_DIR` override in isolated subprocess
      const envRes = spawnSync(
        process.execPath,
        [
          "--input-type=module",
          "-e",
          `import { loadTypeScript } from ${JSON.stringify(path.join(PKG_DIR, "resolve-asar.mjs"))}; const ts = await loadTypeScript(); console.log(JSON.stringify({ marker: ts.__marker, version: ts.version }));`,
        ],
        {
          encoding: "utf8",
          env: { ...process.env, T3_ASAR_PNPM_DIR: pnpmDir },
          timeout: 30_000,
        },
      );
      assert.equal(envRes.status, 0, envRes.stderr || envRes.stdout);
      assert.deepEqual(JSON.parse(envRes.stdout.trim()), { marker: "10.0.1", version: "10.0.1" });
    });
  });
});

describe("verifyBuiltServerDist", () => {
  const expected = {
    appVersion: "0.1.17-nightly.20261217.6347",
    buildChannel: "nightly",
    telemetryChannel: "nightly",
    relayUrl: FAKE_RELAY_URL,
    clerkPublishableKey: FAKE_CLERK_KEY,
    clerkCliOAuthClientId: FAKE_CLERK_CLIENT_ID,
    otlpTracesUrl: FAKE_OTLP_URL,
    otlpTracesDataset: FAKE_OTLP_DATASET,
    otlpTracesToken: FAKE_OTLP_TOKEN,
  };

  function writeValidDist(distDir) {
    fs.mkdirSync(distDir, { recursive: true });
    fs.writeFileSync(
      path.join(distDir, "bin.mjs"),
      `import "./hasCloudPublicConfig-Be6ZCwIJ.mjs"; import("./relayTracing-B0aTsPfb.mjs"); import "./config-OLD12345.mjs";`,
    );
    fs.writeFileSync(
      path.join(distDir, "claude-history-worker.mjs"),
      `import { x } from "./worker-AAA11111.mjs"; console.log(x);`,
    );
    fs.writeFileSync(
      path.join(distDir, "worker-AAA11111.mjs"),
      `const example = 'import "./footer.js";'; export const x = 1;`,
    );
    fs.writeFileSync(
      path.join(distDir, "package-VTK12345.mjs"),
      `var e={name:\`t3\`,version:\`${expected.appVersion}\`};export{e};`,
    );
    fs.writeFileSync(
      path.join(distDir, "config-OLD12345.mjs"),
      `const releaseResourceAttributes=(e)=>({"t3code.release.channel":e}),Z="nightly";export const r={...releaseResourceAttributes(Z,x)};`,
    );
    fs.writeFileSync(
      path.join(distDir, "hasCloudPublicConfig-Be6ZCwIJ.mjs"),
      `function readBuildTimeValue(e){return e===void 0?\`\`:e.trim()}const e=normalizeSecureRelayUrl(\`${FAKE_RELAY_URL}\`)??\`\`,t=readBuildTimeValue(\`${FAKE_CLERK_KEY}\`),n=readBuildTimeValue(\`${FAKE_CLERK_CLIENT_ID}\`),r=!!((normalizeSecureRelayUrl(process.env.T3CODE_RELAY_URL??\`\`)??e)&&(process.env.T3CODE_CLERK_PUBLISHABLE_KEY?.trim()||t)&&(process.env.T3CODE_CLERK_CLI_OAUTH_CLIENT_ID?.trim()||n));export{readBuildTimeValue as a,t as n,e as r,n as t};`,
    );
    fs.writeFileSync(
      path.join(distDir, "relayTracing-B0aTsPfb.mjs"),
      `import{a as Er,n as Dr,r as Or,t as Ar}from"./hasCloudPublicConfig-Be6ZCwIJ.mjs";const go={tracesUrl:Er(\`${FAKE_OTLP_URL}\`),tracesDataset:Er(\`${FAKE_OTLP_DATASET}\`),tracesToken:Er(\`${FAKE_OTLP_TOKEN}\`)};function resolveRelayClientTracingConfig(e=process.env,t=go){return e.T3CODE_RELAY_CLIENT_OTLP_TRACES_URL||t.tracesUrl}function resolveLoopbackAuthorizationStage(){return\`nightly\`}`,
    );
  }

  it("verifies a valid built dist and rejects missing entrypoints, dropped OTLP, leaked defines, broken transitive imports, channel/version drift, and redacts token mismatches", () => {
    withTempDir((dir) => {
      const distDir = path.join(dir, "dist");
      writeValidDist(distDir);
      const res = verifyBuiltServerDist(distDir, expected, {
        origEntrypoints: ["bin.mjs", "claude-history-worker.mjs"],
      });
      assert.equal(res.ok, true);
      assert.equal(res.builtConfig.otlpTracesTokenPresent, true);

      // Missing claude-history-worker.mjs
      fs.rmSync(path.join(distDir, "claude-history-worker.mjs"));
      assert.throws(() => verifyBuiltServerDist(distDir, expected), /claude-history-worker\.mjs/);
      writeValidDist(distDir);

      // Dropped OTLP
      fs.writeFileSync(
        path.join(distDir, "relayTracing-B0aTsPfb.mjs"),
        `import{a as Er}from"./hasCloudPublicConfig-Be6ZCwIJ.mjs";const go={tracesUrl:Er(""),tracesDataset:Er(""),tracesToken:Er("")};function resolveRelayClientTracingConfig(e=process.env,t=go){return e.T3CODE_RELAY_CLIENT_OTLP_TRACES_URL||t.tracesUrl}function resolveLoopbackAuthorizationStage(){return\`nightly\`}`,
      );
      assert.throws(() => verifyBuiltServerDist(distDir, expected), /otlpTracesUrl mismatch/);
      writeValidDist(distDir);

      // Mismatched OTLP token -> error MUST redact both built and expected raw tokens!
      const wrongBuiltToken = "wrong-secret-token-must-not-leak-123456";
      fs.writeFileSync(
        path.join(distDir, "relayTracing-B0aTsPfb.mjs"),
        `import{a as Er}from"./hasCloudPublicConfig-Be6ZCwIJ.mjs";const go={tracesUrl:Er(\`${FAKE_OTLP_URL}\`),tracesDataset:Er(\`${FAKE_OTLP_DATASET}\`),tracesToken:Er(\`${wrongBuiltToken}\`)};function resolveRelayClientTracingConfig(e=process.env,t=go){return e.T3CODE_RELAY_CLIENT_OTLP_TRACES_URL||t.tracesUrl}function resolveLoopbackAuthorizationStage(){return\`nightly\`}`,
      );
      assert.throws(
        () => verifyBuiltServerDist(distDir, expected),
        (err) => {
          assert.match(err.message, /otlpTracesToken mismatch/);
          assert.ok(!err.message.includes(wrongBuiltToken), "built raw token leaked in error");
          assert.ok(!err.message.includes(FAKE_OTLP_TOKEN), "expected raw token leaked in error");
          return true;
        },
      );
      writeValidDist(distDir);

      // Missing telemetryChannel fails closed
      fs.writeFileSync(path.join(distDir, "config-OLD12345.mjs"), `export const r = {};`);
      assert.throws(() => verifyBuiltServerDist(distDir, expected), /telemetryChannel missing/);
      // Mismatched telemetryChannel fails closed
      fs.writeFileSync(
        path.join(distDir, "config-OLD12345.mjs"),
        `const releaseResourceAttributes=(e)=>({"t3code.release.channel":e}),Z="dev";export const r={...releaseResourceAttributes(Z,x)};`,
      );
      assert.throws(() => verifyBuiltServerDist(distDir, expected), /telemetryChannel mismatch/);
      writeValidDist(distDir);

      // Missing buildChannel fails closed
      fs.writeFileSync(
        path.join(distDir, "relayTracing-B0aTsPfb.mjs"),
        `import{a as Er}from"./hasCloudPublicConfig-Be6ZCwIJ.mjs";const go={tracesUrl:Er(\`${FAKE_OTLP_URL}\`),tracesDataset:Er(\`${FAKE_OTLP_DATASET}\`),tracesToken:Er(\`${FAKE_OTLP_TOKEN}\`)};function resolveRelayClientTracingConfig(e=process.env,t=go){return e.T3CODE_RELAY_CLIENT_OTLP_TRACES_URL||t.tracesUrl}`,
      );
      assert.throws(() => verifyBuiltServerDist(distDir, expected), /buildChannel missing/);
      // Mismatched buildChannel fails closed
      fs.writeFileSync(
        path.join(distDir, "relayTracing-B0aTsPfb.mjs"),
        `import{a as Er}from"./hasCloudPublicConfig-Be6ZCwIJ.mjs";const go={tracesUrl:Er(\`${FAKE_OTLP_URL}\`),tracesDataset:Er(\`${FAKE_OTLP_DATASET}\`),tracesToken:Er(\`${FAKE_OTLP_TOKEN}\`)};function resolveRelayClientTracingConfig(e=process.env,t=go){return e.T3CODE_RELAY_CLIENT_OTLP_TRACES_URL||t.tracesUrl}function resolveLoopbackAuthorizationStage(){return\`latest\`}`,
      );
      assert.throws(() => verifyBuiltServerDist(distDir, expected), /buildChannel mismatch/);
      writeValidDist(distDir);

      // Wrong / missing APP_VERSION fails closed
      fs.writeFileSync(
        path.join(distDir, "package-VTK12345.mjs"),
        `var e={name:\`t3\`,version:\`0.0.0-wrong\`};export{e};`,
      );
      assert.throws(() => verifyBuiltServerDist(distDir, expected), /APP_VERSION/);
      writeValidDist(distDir);

      // Leaked define literals (both env-driven and repo-local source-embedding defines)
      for (const leakedIdent of [
        "__T3CODE_BUILD_RELAY_URL__",
        "__T3CODE_SERVER_ASSETS__",
        "__T3CODE_PI_MCP_EXTENSION__",
      ]) {
        fs.writeFileSync(
          path.join(distDir, "worker-AAA11111.mjs"),
          `export const x = ${leakedIdent};`,
        );
        assert.throws(() => verifyBuiltServerDist(distDir, expected), /Unresolved __T3CODE_/);
      }
      writeValidDist(distDir);

      // Broken 2nd-level transitive import/export (`claude-history-worker.mjs -> worker-AAA11111.mjs -> missing-level2-ZZZZZZZZ.mjs`)
      fs.writeFileSync(
        path.join(distDir, "worker-AAA11111.mjs"),
        `export * from "./missing-level2-ZZZZZZZZ.mjs"; export const x = 1;`,
      );
      assert.throws(
        () => verifyBuiltServerDist(distDir, expected),
        /Broken relative chunk import.*worker-AAA11111\.mjs -> \.\/missing-level2-ZZZZZZZZ\.mjs/,
      );
      writeValidDist(distDir);

      // Comment-only buildChannel/telemetryChannel spoof fails closed as missing
      fs.writeFileSync(
        path.join(distDir, "config-OLD12345.mjs"),
        `/* const releaseResourceAttributes=(e)=>({"t3code.release.channel":e}); const r={...releaseResourceAttributes("nightly",x)}; */ export const r = {};`,
      );
      assert.throws(() => verifyBuiltServerDist(distDir, expected), /telemetryChannel missing/);
      writeValidDist(distDir);

      fs.writeFileSync(
        path.join(distDir, "relayTracing-B0aTsPfb.mjs"),
        `import{a as Er}from"./hasCloudPublicConfig-Be6ZCwIJ.mjs";const go={tracesUrl:Er(\`${FAKE_OTLP_URL}\`),tracesDataset:Er(\`${FAKE_OTLP_DATASET}\`),tracesToken:Er(\`${FAKE_OTLP_TOKEN}\`)};function resolveRelayClientTracingConfig(e=process.env,t=go){return e.T3CODE_RELAY_CLIENT_OTLP_TRACES_URL||t.tracesUrl} // function resolveLoopbackAuthorizationStage(){return"nightly"}`,
      );
      assert.throws(() => verifyBuiltServerDist(distDir, expected), /buildChannel missing/);
      writeValidDist(distDir);

      // Missing relative .js, .cjs, and ?v=1 .mjs imports fail closed (while plain string literal stays ignored)
      fs.writeFileSync(
        path.join(distDir, "worker-AAA11111.mjs"),
        `import "./missing-helper.js"; export const x = 1;`,
      );
      assert.throws(
        () => verifyBuiltServerDist(distDir, expected),
        /Broken relative chunk import.*worker-AAA11111\.mjs -> \.\/missing-helper\.js/,
      );
      fs.writeFileSync(
        path.join(distDir, "worker-AAA11111.mjs"),
        `export * from "./missing-compat.cjs"; export const x = 1;`,
      );
      assert.throws(
        () => verifyBuiltServerDist(distDir, expected),
        /Broken relative chunk import.*worker-AAA11111\.mjs -> \.\/missing-compat\.cjs/,
      );
      fs.writeFileSync(
        path.join(distDir, "worker-AAA11111.mjs"),
        `const load = () => import("./missing-query.mjs?v=1"); export const x = 1;`,
      );
      assert.throws(
        () => verifyBuiltServerDist(distDir, expected),
        /Broken relative chunk import.*worker-AAA11111\.mjs -> \.\/missing-query\.mjs/,
      );
      writeValidDist(distDir);

      // Broken relative import from bin.mjs
      fs.writeFileSync(
        path.join(distDir, "bin.mjs"),
        `import "./missing-chunk-ZZZZZZZZ.mjs";`,
      );
      assert.throws(() => verifyBuiltServerDist(distDir, expected), /Broken relative chunk import/);
    });
  });

  it("extract-build-config.mjs --verify-dist CLI verifies matching dist and fails on mismatch", async () => {
    await withTempDirAsync(async (dir) => {
      const distDir = path.join(dir, "dist");
      writeValidDist(distDir);
      const asarPath = path.join(dir, "official.asar");
      const serverFiles = {};
      for (const name of fs.readdirSync(distDir)) {
        serverFiles[name] = fs.readFileSync(path.join(distDir, name), "utf8");
      }
      await createSyntheticAsar(asarPath, {
        packageJson: {
          name: "t3code",
          version: expected.appVersion,
          buildVersion: expected.appVersion,
          t3codeCommitHash: "24076bc88d63",
        },
        serverFiles,
      });

      const okRes = runNode(EXTRACT_SCRIPT, ["--verify-dist", asarPath, distDir]);
      assert.equal(okRes.status, 0, okRes.stderr || okRes.stdout);
      assert.ok(!okRes.stdout.includes(FAKE_OTLP_TOKEN), "raw token must never leak in --verify-dist");
      const okJson = JSON.parse(okRes.stdout);
      assert.equal(okJson.ok, true);

      // Corrupt relayUrl in dist -> --verify-dist must exit 1
      fs.writeFileSync(
        path.join(distDir, "hasCloudPublicConfig-Be6ZCwIJ.mjs"),
        serverFiles["hasCloudPublicConfig-Be6ZCwIJ.mjs"].replace(
          FAKE_RELAY_URL,
          "https://tampered.example.test",
        ),
      );
      const badRes = runNode(EXTRACT_SCRIPT, ["--verify-dist", asarPath, distDir]);
      assert.equal(badRes.status, 1);
      const badJson = JSON.parse(badRes.stdout);
      assert.equal(badJson.ok, false);
      assert.match(badJson.error, /relayUrl mismatch/);
    });
  });
});

describe("patch-asar.mjs & inspect-asar-patches.mjs — synthetic ASAR round-trips", () => {
  it("repacks server dist, strips .map, preserves client & unpacked, and verifies stamps/drift/fast-mode", async () => {
    await withTempDirAsync(async (dir) => {
      const origAsar = path.join(dir, "orig.asar");
      const outAsar = path.join(dir, "patched.asar");
      const newDist = path.join(dir, "new-server-dist");
      const patchFile = path.join(dir, "local.patch");
      const overridesDir = path.join(dir, "overrides");
      fs.mkdirSync(newDist, { recursive: true });
      fs.mkdirSync(overridesDir, { recursive: true });
      fs.writeFileSync(patchFile, "diff --git a/a b/a\n+local-patch-v1\n");

      await createSyntheticAsar(origAsar, {
        packageJson: {
          name: "t3code",
          version: "0.1.17-nightly.20261217.6347",
          buildVersion: "0.1.17-nightly.20261217.6347",
          t3codeCommitHash: "24076bc88d63",
        },
        serverFiles: {
          "bin.mjs": `import "./chunk-OLD11111.mjs";`,
          "claude-history-worker.mjs": `import "./chunk-OLD11111.mjs";`,
          "chunk-OLD11111.mjs": `export const marker = "UPSTREAM_MERGED_NEEDLE";`,
        },
      });

      fs.writeFileSync(path.join(newDist, "bin.mjs"), `import "./chunk-NEW22222.mjs";`);
      fs.writeFileSync(
        path.join(newDist, "claude-history-worker.mjs"),
        `import "./chunk-NEW22222.mjs";`,
      );
      fs.writeFileSync(
        path.join(newDist, "chunk-NEW22222.mjs"),
        `export const x = "PATCHED_NEEDLE_OK"; export const y = "UPSTREAM_MERGED_NEEDLE";`,
      );
      fs.writeFileSync(path.join(newDist, "chunk-NEW22222.mjs.map"), `{"version":3}`);

      const patchSha = sha256Text(fs.readFileSync(patchFile, "utf8"));
      const meta = [
        {
          id: "local-test-patch",
          pr: null,
          title: "test local patch",
          patchSha256: patchSha,
        },
      ];

      const packRes = runNode(PATCH_ASAR_SCRIPT, [origAsar, newDist, outAsar], {
        T3_LOCAL_PATCHES_META: JSON.stringify(meta),
      });
      assert.equal(packRes.status, 0, packRes.stderr || packRes.stdout);
      assert.ok(fs.existsSync(outAsar));
      assert.ok(fs.existsSync(`${outAsar}.unpacked/node_modules/native/addon.node`));

      const asar = await loadAsar({ worktreeDir: PATCHED_WORKTREE });
      const outPkg = JSON.parse(asar.extractFile(outAsar, "package.json").toString("utf8"));
      assert.equal(outPkg.t3codeLocalPatches[0].builtForCommit, "24076bc88d63");
      assert.equal(outPkg.t3codeLocalPatches[0].builtForVersion, "0.1.17-nightly.20261217.6347");
      const outHeader = asar.getRawHeader(outAsar).header;
      assert.equal(
        outHeader.files.apps.files.server.files.dist.files["chunk-NEW22222.mjs.map"],
        undefined,
        ".map files must be stripped",
      );

      // Write manifest and inspect full vs --fast
      const manifestPath = path.join(dir, "patches.json");
      fs.writeFileSync(
        manifestPath,
        JSON.stringify({
          patches: [
            {
              id: "local-test-patch",
              kind: "patch",
              path: patchFile,
              verify_needles: ["PATCHED_NEEDLE_OK"],
              enabled: true,
            },
          ],
        }),
      );

      const fullRes = runNode(INSPECT_ASAR_SCRIPT, [outAsar, manifestPath], {
        T3_PATCHES_OVERRIDES_DIR: overridesDir,
      });
      assert.equal(fullRes.status, 0, fullRes.stderr);
      const fullJson = JSON.parse(fullRes.stdout);
      assert.equal(fullJson.hasDesktopMain, true);
      assert.equal(fullJson.checks["local-test-patch"].applied, true);
      assert.equal(fullJson.checks["local-test-patch"].stamped, true);
      assert.equal(fullJson.checks["local-test-patch"].bundleMatched, true);
      assert.deepEqual(fullJson.checks["local-test-patch"].matchedChunks, [
        "apps/server/dist/chunk-NEW22222.mjs",
      ]);

      const fastRes = runNode(INSPECT_ASAR_SCRIPT, ["--fast", outAsar, manifestPath], {
        T3_PATCHES_OVERRIDES_DIR: overridesDir,
      });
      assert.equal(fastRes.status, 0, fastRes.stderr);
      const fastJson = JSON.parse(fastRes.stdout);
      assert.equal(fastJson.fastStampedSkip, true);
      assert.equal(fastJson.checks["local-test-patch"].applied, true);
      assert.equal(fastJson.checks["local-test-patch"].bundleMatched, null);

      // Upstream-merged detection (unstamped origAsar, needle present)
      const mergedManifest = path.join(dir, "merged.json");
      fs.writeFileSync(
        mergedManifest,
        JSON.stringify({
          patches: [
            {
              id: "pr-merged",
              kind: "pr",
              pr: 99999,
              verify_needles: ["UPSTREAM_MERGED_NEEDLE"],
              enabled: true,
            },
          ],
        }),
      );
      const mergedRes = runNode(INSPECT_ASAR_SCRIPT, [origAsar, mergedManifest], {
        T3_PATCHES_OVERRIDES_DIR: overridesDir,
      });
      assert.equal(mergedRes.status, 0, mergedRes.stderr);
      const mergedJson = JSON.parse(mergedRes.stdout);
      assert.equal(mergedJson.checks["pr-merged"].applied, true);
      assert.equal(mergedJson.checks["pr-merged"].stamped, false);
      assert.equal(mergedJson.checks["pr-merged"].bundleMatched, true);

      // Drift local patch SHA -> fails closed & disables --fast skip
      fs.writeFileSync(patchFile, "diff --git a/a b/a\n+local-patch-v2-modified\n");
      const driftRes = runNode(INSPECT_ASAR_SCRIPT, ["--fast", outAsar, manifestPath], {
        T3_PATCHES_OVERRIDES_DIR: overridesDir,
      });
      const driftJson = JSON.parse(driftRes.stdout);
      assert.equal(driftJson.fastStampedSkip, undefined);
      assert.equal(driftJson.checks["local-test-patch"].applied, false);
      assert.equal(driftJson.checks["local-test-patch"].staleLocalPatch, true);

      // Restore patch file, test invalid regex disables --fast & fails closed
      fs.writeFileSync(patchFile, "diff --git a/a b/a\n+local-patch-v1\n");
      const badRegexManifest = path.join(dir, "bad-regex.json");
      fs.writeFileSync(
        badRegexManifest,
        JSON.stringify({
          patches: [
            {
              id: "local-test-patch",
              kind: "patch",
              path: patchFile,
              verify_regexes: ["[unterminated("],
              enabled: true,
            },
          ],
        }),
      );
      const badRegexRes = runNode(INSPECT_ASAR_SCRIPT, ["--fast", outAsar, badRegexManifest], {
        T3_PATCHES_OVERRIDES_DIR: overridesDir,
      });
      const badRegexJson = JSON.parse(badRegexRes.stdout);
      assert.equal(badRegexJson.fastStampedSkip, undefined);
      assert.equal(badRegexJson.invalidRegexes.length, 1);
      assert.equal(badRegexJson.checks["local-test-patch"].applied, false);

      // Orphaned single-file PR override (.patch without .json) fails closed
      fs.writeFileSync(path.join(overridesDir, "pr-merged.patch"), "diff");
      const orphanRes = runNode(INSPECT_ASAR_SCRIPT, [origAsar, mergedManifest], {
        T3_PATCHES_OVERRIDES_DIR: overridesDir,
      });
      const orphanJson = JSON.parse(orphanRes.stdout);
      assert.equal(orphanJson.checks["pr-merged"].applied, false);
      assert.equal(orphanJson.checks["pr-merged"].staleLocalPatch, true);
      fs.rmSync(path.join(overridesDir, "pr-merged.patch"));

      // Desktop verify check disables --fast when desktopMainPatched is false
      const desktopManifest = path.join(dir, "desktop.json");
      fs.writeFileSync(
        desktopManifest,
        JSON.stringify({
          patches: [
            {
              id: "local-test-patch",
              kind: "patch",
              path: patchFile,
              verify_needles: ["PATCHED_NEEDLE_OK"],
              desktop_verify_needles: ["DESKTOP_ONLY_NEEDLE"],
              enabled: true,
            },
          ],
        }),
      );
      const desktopFailRes = runNode(INSPECT_ASAR_SCRIPT, ["--fast", outAsar, desktopManifest], {
        T3_PATCHES_OVERRIDES_DIR: overridesDir,
      });
      const desktopFailJson = JSON.parse(desktopFailRes.stdout);
      assert.equal(desktopFailJson.fastStampedSkip, undefined);
      assert.equal(desktopFailJson.checks["local-test-patch"].desktopMatched, false);

      // Repack WITH patched desktop main.cjs -> desktopMainPatched: true, desktopMatched: true, --fast skips cleanly
      const patchedDesktopMain = path.join(dir, "main.cjs");
      fs.writeFileSync(
        patchedDesktopMain,
        `${FAKE_DESKTOP_MAIN}\nconst marker = "DESKTOP_ONLY_NEEDLE";\n`,
      );
      const outWithDesktopAsar = path.join(dir, "patched-desktop.asar");
      const packDeskRes = runNode(
        PATCH_ASAR_SCRIPT,
        [origAsar, newDist, outWithDesktopAsar, patchedDesktopMain],
        { T3_LOCAL_PATCHES_META: JSON.stringify(meta) },
      );
      assert.equal(packDeskRes.status, 0, packDeskRes.stderr || packDeskRes.stdout);
      const deskFullRes = runNode(INSPECT_ASAR_SCRIPT, [outWithDesktopAsar, desktopManifest], {
        T3_PATCHES_OVERRIDES_DIR: overridesDir,
      });
      const deskFullJson = JSON.parse(deskFullRes.stdout);
      assert.equal(deskFullJson.desktopMainPatched, true);
      assert.equal(deskFullJson.checks["local-test-patch"].desktopMatched, true);
      assert.equal(deskFullJson.checks["local-test-patch"].applied, true);
      assert.ok(
        deskFullJson.checks["local-test-patch"].matchedChunks.includes(
          "apps/desktop/dist-electron/main.cjs",
        ),
      );
      const deskFastRes = runNode(
        INSPECT_ASAR_SCRIPT,
        ["--fast", outWithDesktopAsar, desktopManifest],
        { T3_PATCHES_OVERRIDES_DIR: overridesDir },
      );
      const deskFastJson = JSON.parse(deskFastRes.stdout);
      assert.equal(deskFastJson.fastStampedSkip, true);

      // Active PR override matching vs drifted overrideSha256 & expired override
      const ovPatchTxt = "diff --git a/x b/x\n+pr-override-v1\n";
      const ovSha = sha256Text(ovPatchTxt);
      fs.writeFileSync(path.join(overridesDir, "pr-merged.patch"), ovPatchTxt);
      fs.writeFileSync(
        path.join(overridesDir, "pr-merged.json"),
        JSON.stringify({ override_sha256: ovSha, for_pr_head_oid: "abc123head" }),
      );
      const ovAsar = path.join(dir, "ov.asar");
      await createSyntheticAsar(ovAsar, {
        packageJson: {
          name: "t3code",
          version: "0.1.17-nightly.20261217.6347",
          t3codeCommitHash: "24076bc88d63",
          t3codeLocalPatches: [
            {
              id: "pr-merged",
              builtForCommit: "24076bc88d63",
              prHeadOid: "abc123head",
              overrideSha256: ovSha,
            },
          ],
        },
        serverFiles: {
          "bin.mjs": `export const a = "UPSTREAM_MERGED_NEEDLE";`,
          "claude-history-worker.mjs": `export const b = 2;`,
        },
      });
      const ovOkJson = JSON.parse(
        runNode(INSPECT_ASAR_SCRIPT, ["--fast", ovAsar, mergedManifest], {
          T3_PATCHES_OVERRIDES_DIR: overridesDir,
        }).stdout,
      );
      assert.equal(ovOkJson.fastStampedSkip, true);
      assert.equal(ovOkJson.checks["pr-merged"].overrideActive, true);
      assert.equal(ovOkJson.checks["pr-merged"].applied, true);

      // Drifted override SHA on disk (meta matches new disk SHA, stamp has old SHA) -> fails closed
      const driftedOvTxt = "diff --git a/x b/x\n+pr-override-v2-drifted\n";
      const driftedOvSha = sha256Text(driftedOvTxt);
      fs.writeFileSync(path.join(overridesDir, "pr-merged.patch"), driftedOvTxt);
      fs.writeFileSync(
        path.join(overridesDir, "pr-merged.json"),
        JSON.stringify({ override_sha256: driftedOvSha, for_pr_head_oid: "abc123head" }),
      );
      const ovDriftJson = JSON.parse(
        runNode(INSPECT_ASAR_SCRIPT, ["--fast", ovAsar, mergedManifest], {
          T3_PATCHES_OVERRIDES_DIR: overridesDir,
        }).stdout,
      );
      assert.equal(ovDriftJson.fastStampedSkip, undefined);
      assert.equal(ovDriftJson.checks["pr-merged"].applied, false);
      assert.equal(ovDriftJson.checks["pr-merged"].staleLocalPatch, true);

      // Expired override removed from disk -> must require rebuild
      fs.rmSync(path.join(overridesDir, "pr-merged.patch"));
      fs.rmSync(path.join(overridesDir, "pr-merged.json"));
      const ovExpJson = JSON.parse(
        runNode(INSPECT_ASAR_SCRIPT, ["--fast", ovAsar, mergedManifest], {
          T3_PATCHES_OVERRIDES_DIR: overridesDir,
        }).stdout,
      );
      assert.equal(ovExpJson.fastStampedSkip, undefined);
      assert.equal(ovExpJson.checks["pr-merged"].applied, false);
      assert.equal(ovExpJson.checks["pr-merged"].staleLocalPatch, true);

      // Missing builtForCommit AND wrong builtForCommit on stamp both fail closed when commitHash is present
      const badStampAsar = path.join(dir, "bad-stamp.asar");
      await createSyntheticAsar(badStampAsar, {
        packageJson: {
          name: "t3code",
          version: "0.1.17-nightly.20261217.6347",
          t3codeCommitHash: "24076bc88d63",
          t3codeLocalPatches: [{ id: "local-test-patch", patchSha256: patchSha }],
        },
        serverFiles: {
          "bin.mjs": `export const a = 1;`,
          "claude-history-worker.mjs": `export const b = 2;`,
        },
      });
      const badStampRes = runNode(INSPECT_ASAR_SCRIPT, ["--fast", badStampAsar, manifestPath], {
        T3_PATCHES_OVERRIDES_DIR: overridesDir,
      });
      const badStampJson = JSON.parse(badStampRes.stdout);
      assert.equal(badStampJson.fastStampedSkip, undefined);
      assert.equal(badStampJson.checks["local-test-patch"].stamped, false);
      assert.equal(badStampJson.checks["local-test-patch"].applied, false);

      const wrongCommitAsar = path.join(dir, "wrong-commit-stamp.asar");
      await createSyntheticAsar(wrongCommitAsar, {
        packageJson: {
          name: "t3code",
          version: "0.1.17-nightly.20261217.6347",
          t3codeCommitHash: "24076bc88d63",
          t3codeLocalPatches: [
            { id: "local-test-patch", builtForCommit: "deadbeef0000", patchSha256: patchSha },
          ],
        },
        serverFiles: {
          "bin.mjs": `export const a = 1;`,
          "claude-history-worker.mjs": `export const b = 2;`,
        },
      });
      const wrongCommitJson = JSON.parse(
        runNode(INSPECT_ASAR_SCRIPT, ["--fast", wrongCommitAsar, manifestPath], {
          T3_PATCHES_OVERRIDES_DIR: overridesDir,
        }).stdout,
      );
      assert.equal(wrongCommitJson.fastStampedSkip, undefined);
      assert.equal(wrongCommitJson.checks["local-test-patch"].stamped, false);
      assert.equal(wrongCommitJson.checks["local-test-patch"].applied, false);

      // Missing explicit manifestPath exits non-zero
      const missingManifestRes = runNode(
        INSPECT_ASAR_SCRIPT,
        [outAsar, path.join(dir, "does-not-exist.json")],
        { T3_PATCHES_OVERRIDES_DIR: overridesDir },
      );
      assert.notEqual(missingManifestRes.status, 0);
      assert.match(missingManifestRes.stderr, /Patch manifest not found/);

      // `kind: "patch"` missing `path` field fails closed
      const noPathManifest = path.join(dir, "no-path-patch.json");
      fs.writeFileSync(
        noPathManifest,
        JSON.stringify({
          patches: [
            {
              id: "local-test-patch",
              kind: "patch",
              verify_needles: ["PATCHED_NEEDLE_OK"],
              enabled: true,
            },
          ],
        }),
      );
      const noPathJson = JSON.parse(
        runNode(INSPECT_ASAR_SCRIPT, ["--fast", outAsar, noPathManifest], {
          T3_PATCHES_OVERRIDES_DIR: overridesDir,
        }).stdout,
      );
      assert.equal(noPathJson.fastStampedSkip, undefined);
      assert.equal(noPathJson.checks["local-test-patch"].applied, false);
      assert.equal(noPathJson.checks["local-test-patch"].staleLocalPatch, true);

      // `kind: "patch"` pointing to missing local patch file on disk fails closed
      const missingFileManifest = path.join(dir, "missing-file-patch.json");
      fs.writeFileSync(
        missingFileManifest,
        JSON.stringify({
          patches: [
            {
              id: "local-test-patch",
              kind: "patch",
              path: path.join(dir, "deleted-local.patch"),
              verify_needles: ["PATCHED_NEEDLE_OK"],
              enabled: true,
            },
          ],
        }),
      );
      const missingFileJson = JSON.parse(
        runNode(INSPECT_ASAR_SCRIPT, ["--fast", outAsar, missingFileManifest], {
          T3_PATCHES_OVERRIDES_DIR: overridesDir,
        }).stdout,
      );
      assert.equal(missingFileJson.fastStampedSkip, undefined);
      assert.equal(missingFileJson.checks["local-test-patch"].applied, false);
      assert.equal(missingFileJson.checks["local-test-patch"].staleLocalPatch, true);
    });
  });

  it("patch-asar.mjs removes stale stamps on unstamped repack, rejects same src/dst ASAR, and preserves packed & unpacked symlinks", async () => {
    await withTempDirAsync(async (dir) => {
      const stampedAsar = path.join(dir, "already-stamped.asar");
      const unstampedOut = path.join(dir, "unstamped-out.asar");
      const distDir = path.join(dir, "dist");
      fs.mkdirSync(distDir, { recursive: true });
      fs.writeFileSync(path.join(distDir, "bin.mjs"), `import "./level1-AAA11111.mjs";`);
      fs.writeFileSync(
        path.join(distDir, "claude-history-worker.mjs"),
        `const sample = 'import "./footer.js";'; export const ok = 2;`,
      );
      fs.writeFileSync(path.join(distDir, "level1-AAA11111.mjs"), `export const v = 1;`);

      await createSyntheticAsar(stampedAsar, {
        packageJson: {
          name: "t3code",
          version: "0.1.17-nightly.20261217.6347",
          t3codeCommitHash: "24076bc88d63",
          t3codeLocalPatches: [{ id: "stale-patch", builtForCommit: "24076bc88d63" }],
          t3codeLocalDesktopMainPatched: true,
        },
        serverFiles: {
          "bin.mjs": `export const ok = 1;`,
          "claude-history-worker.mjs": `export const ok = 2;`,
        },
        extraFiles: {
          "assets/c/target.txt": "TARGET",
        },
        unpackedFiles: {
          "node_modules/native/addon.node": "ELF-FAKE-NATIVE",
        },
        symlinks: [
          { path: "assets/b/link.txt", target: "../c/target.txt", unpacked: false },
          { path: "node_modules/native/addon-link.node", target: "addon.node", unpacked: true },
        ],
      });

      // 1. Reject same src/dst ASAR before deleting original
      const origSizeBefore = fs.statSync(stampedAsar).size;
      const sameRes = runNode(PATCH_ASAR_SCRIPT, [stampedAsar, distDir, stampedAsar]);
      assert.notEqual(sameRes.status, 0);
      assert.match(sameRes.stderr, /Refusing to overwrite original app\.asar in place/);
      assert.equal(fs.statSync(stampedAsar).size, origSizeBefore, "original ASAR must stay untouched");

      // 2. Unstamped repack (T3_LOCAL_PATCHES_META unset) MUST strip stale stamps AND preserve packed/unpacked symlinks
      const envWithoutMeta = { ...process.env };
      delete envWithoutMeta.T3_LOCAL_PATCHES_META;
      const repackRes = spawnSync(
        process.execPath,
        [PATCH_ASAR_SCRIPT, stampedAsar, distDir, unstampedOut],
        { encoding: "utf8", env: envWithoutMeta, timeout: 60_000 },
      );
      assert.equal(repackRes.status, 0, repackRes.stderr || repackRes.stdout);

      const asar = await loadAsar({ worktreeDir: PATCHED_WORKTREE });
      const outPkg = JSON.parse(asar.extractFile(unstampedOut, "package.json").toString("utf8"));
      assert.equal(outPkg.t3codeLocalPatches, undefined, "stale t3codeLocalPatches must be removed");
      assert.equal(
        outPkg.t3codeLocalDesktopMainPatched,
        undefined,
        "stale t3codeLocalDesktopMainPatched must be removed",
      );

      const outHeader = asar.getRawHeader(unstampedOut).header;
      assert.equal(
        outHeader.files.assets.files.b.files["link.txt"].link,
        "assets/c/target.txt",
        "packed symlink header target must stay archive-root-relative",
      );
      assert.equal(
        outHeader.files.node_modules.files.native.files["addon-link.node"].link,
        "node_modules/native/addon.node",
        "unpacked symlink header target must stay archive-root-relative",
      );
      assert.equal(
        fs.readlinkSync(path.join(`${unstampedOut}.unpacked`, "node_modules/native/addon-link.node")),
        "addon.node",
      );
    });
  });

  it("patch-asar.mjs fails closed on missing entrypoints, broken direct or 2nd-level chunk imports, unpacked server files, or dropped non-JS assets", async () => {
    await withTempDirAsync(async (dir) => {
      const origAsar = path.join(dir, "orig.asar");
      const outAsar = path.join(dir, "out.asar");
      const badDist = path.join(dir, "bad-dist");
      fs.mkdirSync(badDist, { recursive: true });

      await createSyntheticAsar(origAsar, {
        packageJson: { name: "t3code", version: "0.1.17-nightly.20261217.6347", t3codeCommitHash: "24076bc88d63" },
        serverFiles: {
          "bin.mjs": `export const ok = 1;`,
          "claude-history-worker.mjs": `export const ok = 2;`,
        },
      });

      // Missing claude-history-worker.mjs
      fs.writeFileSync(path.join(badDist, "bin.mjs"), `export const ok = 1;`);
      const r1 = runNode(PATCH_ASAR_SCRIPT, [origAsar, badDist, outAsar]);
      assert.notEqual(r1.status, 0);
      assert.match(r1.stderr, /claude-history-worker\.mjs/);

      // Broken relative import (direct from entrypoint)
      fs.writeFileSync(path.join(badDist, "claude-history-worker.mjs"), `import "./missing-99999999.mjs";`);
      const r2 = runNode(PATCH_ASAR_SCRIPT, [origAsar, badDist, outAsar]);
      assert.notEqual(r2.status, 0);
      assert.match(r2.stderr, /broken server chunk import/i);

      // Broken 2nd-level transitive chunk import (`claude-history-worker.mjs -> mid-AAA11111.mjs -> missing-2nd-BBB22222.mjs`)
      fs.writeFileSync(path.join(badDist, "claude-history-worker.mjs"), `import "./mid-AAA11111.mjs";`);
      fs.writeFileSync(path.join(badDist, "mid-AAA11111.mjs"), `export * from "./missing-2nd-BBB22222.mjs";`);
      const r2b = runNode(PATCH_ASAR_SCRIPT, [origAsar, badDist, outAsar]);
      assert.notEqual(r2b.status, 0);
      assert.match(r2b.stderr, /mid-AAA11111\.mjs -> \.\/missing-2nd-BBB22222\.mjs/);
      fs.rmSync(path.join(badDist, "mid-AAA11111.mjs"));

      // Broken relative .js, .cjs, and ?v=1 .mjs imports rejected by patch-asar.mjs (#12)
      for (const [stmt, expectedTarget] of [
        [`import "./missing-mod.js";`, `./missing-mod.js`],
        [`export * from "./missing-mod.cjs";`, `./missing-mod.cjs`],
        [`const f = () => import("./missing-q.mjs?v=1");`, `./missing-q.mjs`],
      ]) {
        fs.writeFileSync(path.join(badDist, "claude-history-worker.mjs"), stmt);
        const rq = runNode(PATCH_ASAR_SCRIPT, [origAsar, badDist, outAsar]);
        assert.notEqual(rq.status, 0);
        assert.match(rq.stderr, /broken server chunk import/i);
        assert.ok(rq.stderr.includes(expectedTarget), `Expected ${expectedTarget} in: ${rq.stderr}`);
      }

      // Unpacked file inside apps/server/dist
      const unpackedServerAsar = path.join(dir, "unpacked-srv.asar");
      await createSyntheticAsar(unpackedServerAsar, {
        packageJson: { name: "t3code", version: "0.1.17-nightly.20261217.6347" },
        serverFiles: { "bin.mjs": `export const ok = 1;` },
        extraServerUnpacked: { "native.node": "ELF" },
      });
      fs.writeFileSync(path.join(badDist, "claude-history-worker.mjs"), `export const ok = 2;`);
      const r3 = runNode(PATCH_ASAR_SCRIPT, [unpackedServerAsar, badDist, outAsar]);
      assert.notEqual(r3.status, 0);
      assert.match(r3.stderr, /unpacked entry/i);

      // Dropped non-JS asset under apps/server/dist
      const assetAsar = path.join(dir, "asset-srv.asar");
      await createSyntheticAsar(assetAsar, {
        packageJson: { name: "t3code", version: "0.1.17-nightly.20261217.6347" },
        serverFiles: { "bin.mjs": `export const ok = 1;`, "model.wasm": "WASM" },
      });
      const r4 = runNode(PATCH_ASAR_SCRIPT, [assetAsar, badDist, outAsar]);
      assert.notEqual(r4.status, 0);
      assert.match(r4.stderr, /model\.wasm/);
    });
  });
});

describe("live installed app.asar & worktree preflight integration", () => {
  const hasInstalled =
    Boolean(INSTALLED_ASAR) && fs.existsSync(INSTALLED_ASAR) && fs.statSync(INSTALLED_ASAR).isFile();
  const hasValidWorktree = hasValidWorktreeFiles(PATCHED_WORKTREE);
  const explicitAsarInvalid = EXPLICIT_TEST_OFFICIAL_ASAR !== null && !hasInstalled;
  const explicitWorktreeInvalid = EXPLICIT_TEST_WORKTREE_DIR !== null && !hasValidWorktree;
  const skipLiveAsarAndWorktree =
    !explicitAsarInvalid && !explicitWorktreeInvalid && (!hasInstalled || !hasValidWorktree);
  const skipVitestSetup =
    !explicitWorktreeInvalid && (!hasValidWorktree || !fs.existsSync(VITEST_DESKTOP_CFG));

  it(
    "extract-build-config.mjs --check succeeds on installed app.asar + worktree without leaking raw OTLP token",
    { skip: skipLiveAsarAndWorktree },
    async () => {
      if (explicitAsarInvalid) {
        assert.fail(
          `Configured T3_TEST_OFFICIAL_ASAR does not exist or is not a file: ${INSTALLED_ASAR || "<blank>"}`,
        );
      }
      if (explicitWorktreeInvalid) {
        assert.fail(
          `Explicit T3_TEST_WORKTREE_DIR (${PATCHED_WORKTREE || "<blank>"}) is missing apps/server/vite.config.ts or apps/desktop/vite.config.ts`,
        );
      }
      assert.ok(hasInstalled, `Default official app.asar does not exist or is not a file: ${INSTALLED_ASAR}`);
      assert.ok(
        hasValidWorktree,
        `Worktree (${PATCHED_WORKTREE}) is missing apps/server/vite.config.ts or apps/desktop/vite.config.ts`,
      );
      const rawConfig = await extractBuildConfigFromAsar(INSTALLED_ASAR, {
        worktreeDir: PATCHED_WORKTREE,
      });
      const res = runNode(EXTRACT_SCRIPT, ["--check", INSTALLED_ASAR, PATCHED_WORKTREE]);
      assert.equal(res.status, 0, res.stderr || res.stdout);
      const parsed = JSON.parse(res.stdout);
      assert.equal(parsed.ok, true);
      assert.equal(parsed.config.relayUrl, "https://relay.t3.codes");
      assert.ok(parsed.config.clerkPublishableKey.startsWith("pk_live_"));
      assert.ok(parsed.config.clerkCliOAuthClientId.length >= 8);
      assert.equal(parsed.config.clerkJwtTemplate, "t3-relay");
      assert.equal(parsed.config.otlpTracesToken, undefined);
      assert.equal(parsed.config.provenance.otlpTraces.presentInBundle, true);
      assert.equal(parsed.config.provenance.otlpTraces.configured, true);
      assert.ok(parsed.config.otlpTracesUrl.startsWith("https://"), "official OTLP traces URL must be extracted");
      assert.ok(parsed.config.otlpTracesDataset.length > 0, "official OTLP dataset must be extracted");
      assert.equal(parsed.config.otlpTracesTokenPresent, true);
      assert.ok(parsed.config.otlpTracesTokenLength > 0, "official OTLP token must be non-empty");
      assert.match(parsed.config.otlpTracesTokenSha256Prefix, /^[0-9a-f]{12}$/);
      assert.equal(parsed.config.otlpTracesTokenLength, rawConfig.otlpTracesToken.length);
      assert.ok(!res.stdout.includes(rawConfig.otlpTracesToken), "raw OTLP token must never appear in stdout");
      assert.deepEqual(parsed.config.warnings, []);
      assert.equal(parsed.defineDrift.ok, true);
    },
  );

  it(
    "build-server.mjs --check and build-desktop-main.mjs --check succeed in <1s without building",
    { skip: skipLiveAsarAndWorktree },
    () => {
      if (explicitAsarInvalid) {
        assert.fail(
          `Configured T3_TEST_OFFICIAL_ASAR does not exist or is not a file: ${INSTALLED_ASAR || "<blank>"}`,
        );
      }
      if (explicitWorktreeInvalid) {
        assert.fail(
          `Explicit T3_TEST_WORKTREE_DIR (${PATCHED_WORKTREE || "<blank>"}) is missing apps/server/vite.config.ts or apps/desktop/vite.config.ts`,
        );
      }
      assert.ok(hasInstalled, `Default official app.asar does not exist or is not a file: ${INSTALLED_ASAR}`);
      assert.ok(
        hasValidWorktree,
        `Worktree (${PATCHED_WORKTREE}) is missing apps/server/vite.config.ts or apps/desktop/vite.config.ts`,
      );
      const srv = runNode(BUILD_SERVER_SCRIPT, ["--check", INSTALLED_ASAR, PATCHED_WORKTREE]);
      assert.equal(srv.status, 0, srv.stderr || srv.stdout);
      const srvJson = JSON.parse(srv.stdout);
      assert.equal(srvJson.ok, true);
      assert.equal(srvJson.target, "server");

      const desk = runNode(BUILD_DESKTOP_SCRIPT, ["--check", INSTALLED_ASAR, PATCHED_WORKTREE]);
      assert.equal(desk.status, 0, desk.stderr || desk.stdout);
      const deskJson = JSON.parse(desk.stdout);
      assert.equal(deskJson.ok, true);
      assert.equal(deskJson.target, "desktop-main");
      assert.equal(deskJson.connectConfigConfigured, true);
    },
  );

  it(
    "vitest-desktop-node.config.mjs setupFiles exist in worktree",
    { skip: skipVitestSetup },
    () => {
      assert.ok(
        hasValidWorktree,
        `Explicit T3_TEST_WORKTREE_DIR (${PATCHED_WORKTREE || "<blank>"}) is missing apps/server/vite.config.ts or apps/desktop/vite.config.ts`,
      );
      assert.ok(fs.existsSync(VITEST_DESKTOP_CFG), `Missing ${VITEST_DESKTOP_CFG}`);
      const cfgTxt = fs.readFileSync(VITEST_DESKTOP_CFG, "utf8");
      const matches = [...cfgTxt.matchAll(/path\.resolve\(cwd,\s*["']([^"']+)["']\)/g)].map(
        (m) => m[1],
      );
      assert.ok(matches.length >= 3, "Expected at least 3 setupFiles in vitest-desktop-node.config.mjs");
      const desktopDir = path.join(PATCHED_WORKTREE, "apps", "desktop");
      for (const rel of matches) {
        const abs = path.resolve(desktopDir, rel);
        assert.ok(fs.existsSync(abs), `Missing setupFile referenced by vitest-desktop-node.config.mjs: ${abs}`);
      }
    },
  );
});
