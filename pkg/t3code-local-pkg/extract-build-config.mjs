#!/usr/bin/env node
/**
 * Chunk-agnostic, multi-strategy extractor and validator for T3 Code build-time
 * public constants embedded in official `app.asar` bundles or freshly built
 * `apps/server/dist` directories.
 *
 * Also performs `vite.config.ts` define-key drift detection and post-build
 * server bundle verification.
 *
 * CLI usage:
 *   node extract-build-config.mjs --check <official-app.asar> [worktree-dir]
 *   node extract-build-config.mjs --verify-dist <official-app.asar> <server-dist-dir>
 */
import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { loadAsar, loadTypeScript } from "./resolve-asar.mjs";

const tsApi = await loadTypeScript().catch(() => null);

export const KNOWN_SERVER_DEFINE_KEYS = new Set([
  "__T3CODE_BUILD_CHANNEL__",
  "__T3CODE_TELEMETRY_CHANNEL__",
  "__T3CODE_BUILD_RELAY_URL__",
  "__T3CODE_BUILD_CLERK_PUBLISHABLE_KEY__",
  "__T3CODE_BUILD_CLERK_CLI_OAUTH_CLIENT_ID__",
  "__T3CODE_BUILD_RELAY_CLIENT_OTLP_TRACES_URL__",
  "__T3CODE_BUILD_RELAY_CLIENT_OTLP_TRACES_DATASET__",
  "__T3CODE_BUILD_RELAY_CLIENT_OTLP_TRACES_TOKEN__",
]);

// Self-contained repo-local source-embedding defines injected directly by
// apps/server/vite.config.ts from checked-in files (no env vars or app.asar extraction).
export const KNOWN_SERVER_SOURCE_DEFINE_KEYS = new Set([
  "__T3CODE_PI_MCP_EXTENSION__",
  "__T3CODE_SERVER_ASSETS__",
]);

export const KNOWN_DESKTOP_DEFINE_KEYS = new Set([
  "__T3CODE_BUILD_CLERK_PUBLISHABLE_KEY__",
  "__T3CODE_BUILD_CONNECT_CONFIG__",
]);

export const PUBLIC_CONFIG_ENV_KEYS_TO_SCRUB = Object.freeze([
  "T3CODE_PACK_EXE",
  "T3CODE_PACK_EXE_TARGET",
  "T3CODE_CLI_ASSET_DIR",
  "T3CODE_RELAY_URL",
  "VITE_T3CODE_RELAY_URL",
  "T3CODE_CLERK_PUBLISHABLE_KEY",
  "VITE_CLERK_PUBLISHABLE_KEY",
  "EXPO_PUBLIC_CLERK_PUBLISHABLE_KEY",
  "T3CODE_CLERK_JWT_TEMPLATE",
  "VITE_CLERK_JWT_TEMPLATE",
  "EXPO_PUBLIC_CLERK_JWT_TEMPLATE",
  "T3CODE_CLERK_CLI_OAUTH_CLIENT_ID",
  "VITE_CLERK_CLI_OAUTH_CLIENT_ID",
  "T3CODE_RELAY_CLIENT_OTLP_TRACES_URL",
  "VITE_RELAY_OTLP_TRACES_URL",
  "T3CODE_RELAY_CLIENT_OTLP_TRACES_DATASET",
  "VITE_RELAY_OTLP_TRACES_DATASET",
  "T3CODE_RELAY_CLIENT_OTLP_TRACES_TOKEN",
  "VITE_RELAY_OTLP_TRACES_TOKEN",
  "T3CODE_MOBILE_OTLP_TRACES_URL",
  "EXPO_PUBLIC_OTLP_TRACES_URL",
  "T3CODE_MOBILE_OTLP_TRACES_DATASET",
  "EXPO_PUBLIC_OTLP_TRACES_DATASET",
  "T3CODE_MOBILE_OTLP_TRACES_TOKEN",
  "EXPO_PUBLIC_OTLP_TRACES_TOKEN",
]);

const SERVER_BUNDLE_FILE_RE = /\.[mc]?js$/;
// Rolldown emits 8-char base64url hashes (e.g. `-Be6ZCwIJ.mjs`, `-D-URXPfl.mjs`, `-r2c0cihu.mjs`).
// Require at least one uppercase letter, digit, or underscore inside the 8-char suffix so
// lowercase kebab-case entrypoints like `codex-launcher.mjs` or `my-a-worker.mjs` are never
// misclassified as hashed chunks.
const HASHED_CHUNK_RE = /-(?=[A-Za-z0-9_-]{0,7}[A-Z0-9_])[A-Za-z0-9_-]{8}\.[mc]?js$/;
const UNRESOLVED_DEFINE_EXTRA_KEYS = [
  ...new Set([
    ...KNOWN_SERVER_DEFINE_KEYS,
    ...KNOWN_SERVER_SOURCE_DEFINE_KEYS,
    ...KNOWN_DESKTOP_DEFINE_KEYS,
  ]),
]
  .filter((k) => !/^__T3CODE_(?:BUILD|TELEMETRY)_[A-Z0-9_]+__$/.test(k))
  .sort();

export const UNRESOLVED_DEFINE_RE = new RegExp(
  `\\b(?:__T3CODE_(?:BUILD|TELEMETRY)_[A-Z0-9_]+__${
    UNRESOLVED_DEFINE_EXTRA_KEYS.length > 0
      ? `|${UNRESOLVED_DEFINE_EXTRA_KEYS.map((k) => k.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join("|")}`
      : ""
  })\\b`,
  "g",
);
const T3CODE_DEFINE_KEY_RE = /^__T3CODE_[A-Z0-9_]+__$/;

export function isHashedChunkFilename(name) {
  return HASHED_CHUNK_RE.test(name);
}

export function scrubPublicConfigEnv(baseEnv = process.env) {
  const clean = { ...baseEnv };
  for (const key of PUBLIC_CONFIG_ENV_KEYS_TO_SCRUB) {
    delete clean[key];
  }
  return clean;
}

export function normalizeSecureRelayUrl(value) {
  if (typeof value !== "string") return null;
  try {
    const parsed = new URL(value.trim());
    if (
      parsed.protocol !== "https:" ||
      parsed.username.length > 0 ||
      parsed.password.length > 0 ||
      parsed.search.length > 0 ||
      parsed.hash.length > 0 ||
      !/^\/+$/u.test(parsed.pathname)
    ) {
      return null;
    }
    return parsed.origin;
  } catch {
    return null;
  }
}

export function validateRelayUrl(value) {
  return normalizeSecureRelayUrl(value) !== null;
}

export function validateClerkPublishableKey(key) {
  if (typeof key !== "string" || !/^pk_(?:live|test)_[A-Za-z0-9+/=_-]+$/.test(key)) {
    return false;
  }
  const encoded = key.split("_").slice(2).join("_");
  if (!encoded) return false;
  try {
    const decoded = Buffer.from(encoded, "base64").toString("utf8");
    if (!decoded.endsWith("$")) return false;
    const host = decoded.slice(0, -1);
    return /^[a-z0-9.-]+\.[a-z]{2,}$/i.test(host);
  } catch {
    return false;
  }
}

export function validateClerkCliOAuthClientId(value) {
  return typeof value === "string" && /^[A-Za-z0-9_-]{8,128}$/.test(value);
}

export function validateHttpsUrl(value) {
  if (typeof value !== "string" || !value.trim()) return false;
  try {
    const parsed = new URL(value.trim());
    return parsed.protocol === "https:";
  } catch {
    return false;
  }
}

export function deriveChannelsFromVersion(appVersion) {
  if (!appVersion || typeof appVersion !== "string") {
    return { telemetryChannel: null, buildChannel: null };
  }
  const telemetryChannel = /-(?:nightly|preview)\./.test(appVersion)
    ? appVersion.includes("-preview.")
      ? "preview"
      : "nightly"
    : "stable";
  const buildChannel = /^[^-+]+-(?:nightly|preview)\./.test(appVersion) ? "nightly" : "latest";
  return { telemetryChannel, buildChannel };
}

export function redactBuildConfig(config) {
  const token = typeof config.otlpTracesToken === "string" ? config.otlpTracesToken : "";
  const { otlpTracesToken: _redacted, ...rest } = config;
  return {
    ...rest,
    otlpTracesTokenPresent: token.length > 0,
    otlpTracesTokenLength: token.length,
    otlpTracesTokenSha256Prefix: token
      ? crypto.createHash("sha256").update(token, "utf8").digest("hex").slice(0, 12)
      : null,
  };
}

function escapeRegExp(str) {
  return str.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

function decodeJsStringLiteral(quote, raw) {
  if (quote === "`" && /(?:^|[^\\])(?:\\\\)*\$\{/.test(raw)) {
    return null;
  }
  return raw.replace(
    /\\(u\{[0-9a-fA-F]+\}|u[0-9a-fA-F]{4}|x[0-9a-fA-F]{2}|[nrtbfv0\\'\"`]|.)/g,
    (_, esc) => {
      if (esc === "n") return "\n";
      if (esc === "r") return "\r";
      if (esc === "t") return "\t";
      if (esc === "b") return "\b";
      if (esc === "f") return "\f";
      if (esc === "v") return "\v";
      if (esc === "0") return "\0";
      if (esc.startsWith("u{")) {
        return String.fromCodePoint(parseInt(esc.slice(2, -1), 16));
      }
      if (esc.startsWith("u")) {
        return String.fromCharCode(parseInt(esc.slice(1), 16));
      }
      if (esc.startsWith("x")) {
        return String.fromCharCode(parseInt(esc.slice(1), 16));
      }
      return esc;
    },
  );
}

const REGEX_PREV_KEYWORDS = new Set([
  "return",
  "case",
  "throw",
  "in",
  "of",
  "typeof",
  "void",
  "delete",
  "new",
  "yield",
  "await",
  "else",
  "do",
  "export",
  "default",
  "instanceof",
  "extends",
]);

const REGEX_PREV_PUNCTS = new Set([
  "(",
  "[",
  "{",
  "}",
  ",",
  ";",
  ":",
  "=",
  "+=",
  "-=",
  "*=",
  "/=",
  "%=",
  "**=",
  "<<=",
  ">>=",
  ">>>=",
  "&=",
  "^=",
  "|=",
  "&&=",
  "||=",
  "??=",
  "!",
  "?",
  "&&",
  "||",
  "??",
  "&",
  "|",
  "^",
  "~",
  "+",
  "-",
  "*",
  "**",
  "%",
  "<",
  "<=",
  ">",
  ">=",
  "==",
  "!=",
  "===",
  "!==",
  "=>",
  "...",
]);

const CONDITION_KEYWORDS = new Set(["if", "while", "for", "with"]);

function isIdentStartCode(code) {
  return (
    (code >= 65 && code <= 90) ||
    (code >= 97 && code <= 122) ||
    code === 95 ||
    code === 36
  );
}

function isIdentPartCode(code) {
  return isIdentStartCode(code) || (code >= 48 && code <= 57);
}

function isLineTerminatorCode(code) {
  return code === 10 || code === 13 || code === 0x2028 || code === 0x2029;
}

function isWhitespaceCode(code) {
  return (
    code === 32 ||
    code === 9 ||
    code === 10 ||
    code === 13 ||
    code === 12 ||
    code === 11 ||
    code === 0xfeff ||
    code === 0x2028 ||
    code === 0x2029
  );
}

/**
 * Streaming JS/TS lexical scanner respecting hashbangs, `//` and `/* *\/` comments,
 * single/double-quoted strings, nested template literals with `${...}` expressions,
 * and regex literals (with division disambiguation).
 *
 * Calls `onToken(type, value, start, end, extra)` for each token.
 * Returning `false` from `onToken` stops scanning early.
 */
export function scanJsTokens(source, onToken) {
  const len = source.length;
  let i = 0;
  let prevType = null;
  let prevValue = "";
  let prevAllowsRegex = true;
  let braceDepth = 0;
  const templateBraceStack = [];
  const parenKindStack = [];

  // Optional hashbang at offset 0
  if (len >= 2 && source.charCodeAt(0) === 35 && source.charCodeAt(1) === 33) {
    i = 2;
    while (i < len && !isLineTerminatorCode(source.charCodeAt(i))) i += 1;
  }

  function emit(type, value, start, end, extra) {
    const keepGoing = onToken(type, value, start, end, extra);
    prevType = type;
    prevValue = value;
    if (type === "ident") {
      prevAllowsRegex = REGEX_PREV_KEYWORDS.has(value);
    } else if (type === "punct") {
      if (value === ")") {
        const kind = parenKindStack.length > 0 ? parenKindStack.pop() : "expr";
        prevAllowsRegex = kind === "cond";
      } else {
        prevAllowsRegex = REGEX_PREV_PUNCTS.has(value);
      }
    } else if (type === "template_head" || type === "template_middle") {
      prevAllowsRegex = true;
    } else {
      prevAllowsRegex = false;
    }
    return keepGoing !== false;
  }

  function scanTemplateChunk(startIdx, isContinuation) {
    let j = startIdx + 1;
    while (j < len) {
      const cc = source.charCodeAt(j);
      if (cc === 92 /* \ */ && j + 1 < len) {
        j += 2;
        continue;
      }
      if (cc === 96 /* ` */) {
        const end = j + 1;
        const type = isContinuation ? "template_tail" : "template_no_sub";
        const raw = source.slice(startIdx + 1, j);
        i = end;
        return emit(type, raw, startIdx, end, "`");
      }
      if (cc === 36 /* $ */ && j + 1 < len && source.charCodeAt(j + 1) === 123 /* { */) {
        const end = j + 2;
        const type = isContinuation ? "template_middle" : "template_head";
        const raw = source.slice(startIdx + 1, j);
        templateBraceStack.push(braceDepth);
        braceDepth += 1;
        i = end;
        return emit(type, raw, startIdx, end, "`");
      }
      j += 1;
    }
    i = len;
    return emit(
      isContinuation ? "template_tail" : "template_no_sub",
      source.slice(startIdx + 1, len),
      startIdx,
      len,
      "`",
    );
  }

  while (i < len) {
    const cc = source.charCodeAt(i);

    if (isWhitespaceCode(cc)) {
      i += 1;
      continue;
    }

    // Comments or regex or `/` operator
    if (cc === 47 /* / */) {
      const next = i + 1 < len ? source.charCodeAt(i + 1) : 0;
      if (next === 47 /* // */) {
        i += 2;
        while (i < len && !isLineTerminatorCode(source.charCodeAt(i))) i += 1;
        continue;
      }
      if (next === 42 /* /* */) {
        i += 2;
        while (i + 1 < len && !(source.charCodeAt(i) === 42 && source.charCodeAt(i + 1) === 47)) {
          i += 1;
        }
        i = i + 1 < len ? i + 2 : len;
        continue;
      }
      if (prevAllowsRegex) {
        const start = i;
        i += 1;
        let inClass = false;
        while (i < len) {
          const rcc = source.charCodeAt(i);
          if (rcc === 92 /* \ */ && i + 1 < len) {
            i += 2;
            continue;
          }
          if (rcc === 91 /* [ */) {
            inClass = true;
          } else if (rcc === 93 /* ] */) {
            inClass = false;
          } else if (rcc === 47 /* / */ && !inClass) {
            i += 1;
            while (i < len && isIdentStartCode(source.charCodeAt(i))) i += 1;
            break;
          } else if (isLineTerminatorCode(rcc)) {
            break;
          }
          i += 1;
        }
        if (!emit("regex", source.slice(start, i), start, i)) return;
        continue;
      }
    }

    // Single or double quoted string
    if (cc === 39 /* ' */ || cc === 34 /* " */) {
      const start = i;
      const quote = source[i];
      i += 1;
      while (i < len) {
        const scc = source.charCodeAt(i);
        if (scc === 92 /* \ */ && i + 1 < len) {
          i += 2;
          continue;
        }
        if (scc === cc) {
          i += 1;
          break;
        }
        if (scc === 10 || scc === 13) {
          break;
        }
        i += 1;
      }
      const raw = source.slice(start + 1, source.charCodeAt(i - 1) === cc ? i - 1 : i);
      if (!emit("string", raw, start, i, quote)) return;
      continue;
    }

    // Template literal
    if (cc === 96 /* ` */) {
      if (!scanTemplateChunk(i, false)) return;
      continue;
    }

    // Braces (including template `${ ... }` closing)
    if (cc === 123 /* { */) {
      const start = i;
      braceDepth += 1;
      i += 1;
      if (!emit("punct", "{", start, i)) return;
      continue;
    }
    if (cc === 125 /* } */) {
      if (
        templateBraceStack.length > 0 &&
        braceDepth - 1 === templateBraceStack[templateBraceStack.length - 1]
      ) {
        templateBraceStack.pop();
        braceDepth -= 1;
        if (!scanTemplateChunk(i, true)) return;
        continue;
      }
      const start = i;
      if (braceDepth > 0) braceDepth -= 1;
      i += 1;
      if (!emit("punct", "}", start, i)) return;
      continue;
    }

    // Parens (track condition parens for regex disambiguation)
    if (cc === 40 /* ( */) {
      const start = i;
      const isCond = prevType === "ident" && CONDITION_KEYWORDS.has(prevValue);
      parenKindStack.push(isCond ? "cond" : "expr");
      i += 1;
      if (!emit("punct", "(", start, i)) return;
      continue;
    }

    // Identifiers & keywords
    if (isIdentStartCode(cc)) {
      const start = i;
      i += 1;
      while (i < len && isIdentPartCode(source.charCodeAt(i))) i += 1;
      if (!emit("ident", source.slice(start, i), start, i)) return;
      continue;
    }

    // Numbers
    if ((cc >= 48 && cc <= 57) || (cc === 46 && i + 1 < len && source.charCodeAt(i + 1) >= 48 && source.charCodeAt(i + 1) <= 57)) {
      const start = i;
      i += 1;
      while (i < len) {
        const ncc = source.charCodeAt(i);
        if (
          (ncc >= 48 && ncc <= 57) ||
          (ncc >= 65 && ncc <= 90) ||
          (ncc >= 97 && ncc <= 122) ||
          ncc === 95 ||
          ncc === 46
        ) {
          if (
            (ncc === 101 || ncc === 69) &&
            i + 1 < len &&
            (source.charCodeAt(i + 1) === 43 || source.charCodeAt(i + 1) === 45)
          ) {
            i += 2;
            continue;
          }
          i += 1;
          continue;
        }
        break;
      }
      if (!emit("number", source.slice(start, i), start, i)) return;
      continue;
    }

    // Multi-char and single-char punctuation
    const start = i;
    const ch = source[i];
    const two = source.slice(i, i + 2);
    const three = source.slice(i, i + 3);
    const four = source.slice(i, i + 4);
    let tok = ch;
    if (four === ">>>=") {
      tok = four;
    } else if (
      three === "..." ||
      three === "===" ||
      three === "!==" ||
      three === ">>>" ||
      three === "<<=" ||
      three === ">>=" ||
      three === "&&=" ||
      three === "||=" ||
      three === "??=" ||
      three === "**="
    ) {
      tok = three;
    } else if (
      two === "?." ||
      two === "=>" ||
      two === "==" ||
      two === "!=" ||
      two === "<=" ||
      two === ">=" ||
      two === "&&" ||
      two === "||" ||
      two === "??" ||
      two === "++" ||
      two === "--" ||
      two === "<<" ||
      two === ">>" ||
      two === "**" ||
      two === "+=" ||
      two === "-=" ||
      two === "*=" ||
      two === "/=" ||
      two === "%=" ||
      two === "&=" ||
      two === "|=" ||
      two === "^="
    ) {
      tok = two;
    }
    i += tok.length;
    if (!emit("punct", tok, start, i)) return;
  }
}

export function tokenizeJs(source) {
  const tokens = [];
  scanJsTokens(source, (type, value, start, end, quote) => {
    tokens.push(quote !== undefined ? { type, value, start, end, quote } : { type, value, start, end });
  });
  return tokens;
}

/**
 * Strip JS/TS line & block comments while preserving string, template, and regex literals.
 */
export function stripJsComments(source) {
  let out = "";
  let lastEnd = 0;
  scanJsTokens(source, (_type, _value, start, end) => {
    // Preserve newlines from skipped gaps (whitespace/comments) so line structure stays intact.
    if (start > lastEnd) {
      const gap = source.slice(lastEnd, start);
      const newlines = gap.match(/\n|\r(?!\n)|\u2028|\u2029/g);
      out += newlines ? newlines.join("") + " " : " ";
    }
    out += source.slice(start, end);
    lastEnd = end;
  });
  return out;
}

/**
 * Extract balanced `{ ... }` starting at `openIdx`, skipping string, template, regex literals & comments.
 */
function extractBalancedBraces(src, openIdx) {
  if (src[openIdx] !== "{") return null;
  let depth = 0;
  let result = null;
  scanJsTokens(src.slice(openIdx), (type, value, _start, end) => {
    if (type === "punct") {
      if (value === "{") {
        depth += 1;
      } else if (value === "}") {
        depth -= 1;
        if (depth === 0) {
          result = src.slice(openIdx, openIdx + end);
          return false;
        }
      }
    }
    return true;
  });
  return result;
}

function decodeTokenString(type, value, quote) {
  if (type === "string") return decodeJsStringLiteral(quote || '"', value);
  if (type === "template_no_sub") return decodeJsStringLiteral("`", value);
  return null;
}

function parseSpecifierList(specList) {
  const pairs = [];
  for (const part of specList.split(",")) {
    const trimmed = part.trim();
    if (!trimmed) continue;
    const asMatch = trimmed.match(/^([A-Za-z_$][\w$]*)\s+as\s+([A-Za-z_$][\w$]*)$/);
    if (asMatch) {
      pairs.push([asMatch[1], asMatch[2]]);
    } else if (/^[A-Za-z_$][\w$]*$/.test(trimmed)) {
      pairs.push([trimmed, trimmed]);
    }
  }
  return pairs;
}

function parseEsmImports(code) {
  const map = new Map();
  if (!code.includes("import")) return map;
  const tokens = tokenizeJs(code);
  for (let idx = 0; idx < tokens.length; idx += 1) {
    const tok = tokens[idx];
    if (tok.type !== "ident" || tok.value !== "import") continue;
    const prev = idx > 0 ? tokens[idx - 1] : null;
    if (prev && prev.type === "punct" && (prev.value === "." || prev.value === "?.")) continue;
    let j = idx + 1;
    // Skip optional `type` modifier or default import before `{`
    if (tokens[j]?.type === "ident" && tokens[j].value === "type") j += 1;
    if (tokens[j]?.type === "ident" && tokens[j + 1]?.type === "punct" && tokens[j + 1].value === ",") {
      j += 2;
    }
    if (tokens[j]?.type !== "punct" || tokens[j].value !== "{") continue;
    const braceStart = tokens[j].start + 1;
    let k = j + 1;
    while (k < tokens.length && !(tokens[k].type === "punct" && tokens[k].value === "}")) k += 1;
    if (k >= tokens.length) continue;
    const braceEnd = tokens[k].start;
    if (
      tokens[k + 1]?.type === "ident" &&
      tokens[k + 1].value === "from" &&
      (tokens[k + 2]?.type === "string" || tokens[k + 2]?.type === "template_no_sub")
    ) {
      const fromRel = decodeTokenString(tokens[k + 2].type, tokens[k + 2].value, tokens[k + 2].quote);
      if (fromRel && fromRel.startsWith(".")) {
        for (const [importedName, localName] of parseSpecifierList(code.slice(braceStart, braceEnd))) {
          map.set(localName, { fromRel, importedName });
        }
      }
    }
  }
  return map;
}

function parseEsmExports(code) {
  const localMap = new Map();
  const reExportMap = new Map();
  const starExportRels = [];
  if (!code.includes("export")) return { localMap, reExportMap, starExportRels };

  const tokens = tokenizeJs(code);
  for (let idx = 0; idx < tokens.length; idx += 1) {
    const tok = tokens[idx];
    if (tok.type !== "ident" || tok.value !== "export") continue;
    const prev = idx > 0 ? tokens[idx - 1] : null;
    if (prev && prev.type === "punct" && (prev.value === "." || prev.value === "?.")) continue;
    const next = tokens[idx + 1];
    if (!next) continue;

    // `export * from "./chunk.mjs"` (NOT `export * as ns from ...`)
    if (
      next.type === "punct" &&
      next.value === "*" &&
      tokens[idx + 2]?.type === "ident" &&
      tokens[idx + 2].value === "from" &&
      (tokens[idx + 3]?.type === "string" || tokens[idx + 3]?.type === "template_no_sub")
    ) {
      const fromRel = decodeTokenString(tokens[idx + 3].type, tokens[idx + 3].value, tokens[idx + 3].quote);
      if (fromRel && fromRel.startsWith(".") && !starExportRels.includes(fromRel)) {
        starExportRels.push(fromRel);
      }
      continue;
    }

    // `export { ... }` or `export { ... } from "./chunk.mjs"`
    if (next.type === "punct" && next.value === "{") {
      const braceStart = next.start + 1;
      let k = idx + 2;
      while (k < tokens.length && !(tokens[k].type === "punct" && tokens[k].value === "}")) k += 1;
      if (k >= tokens.length) continue;
      const braceEnd = tokens[k].start;
      const specPairs = parseSpecifierList(code.slice(braceStart, braceEnd));
      if (
        tokens[k + 1]?.type === "ident" &&
        tokens[k + 1].value === "from" &&
        (tokens[k + 2]?.type === "string" || tokens[k + 2]?.type === "template_no_sub")
      ) {
        const fromRel = decodeTokenString(tokens[k + 2].type, tokens[k + 2].value, tokens[k + 2].quote);
        if (fromRel && fromRel.startsWith(".")) {
          for (const [importedName, exportedName] of specPairs) {
            reExportMap.set(exportedName, { fromRel, importedName });
          }
        }
      } else {
        for (const [localName, exportedName] of specPairs) {
          localMap.set(exportedName, localName);
        }
      }
      continue;
    }

    // `export const|let|var|function|class name`
    if (
      next.type === "ident" &&
      (next.value === "const" ||
        next.value === "let" ||
        next.value === "var" ||
        next.value === "function" ||
        next.value === "class")
    ) {
      let nameIdx = idx + 2;
      if (next.value === "function" && tokens[nameIdx]?.type === "punct" && tokens[nameIdx].value === "*") {
        nameIdx += 1;
      }
      if (tokens[nameIdx]?.type === "ident") {
        localMap.set(tokens[nameIdx].value, tokens[nameIdx].value);
      }
    } else if (
      next.type === "ident" &&
      next.value === "async" &&
      tokens[idx + 2]?.type === "ident" &&
      tokens[idx + 2].value === "function" &&
      tokens[idx + 3]?.type === "ident"
    ) {
      localMap.set(tokens[idx + 3].value, tokens[idx + 3].value);
    }
  }

  return { localMap, reExportMap, starExportRels };
}

function stripSpecifierQueryHash(specifier) {
  const qIdx = specifier.indexOf("?");
  const hIdx = specifier.indexOf("#");
  let cut = specifier.length;
  if (qIdx !== -1 && qIdx < cut) cut = qIdx;
  if (hIdx !== -1 && hIdx < cut) cut = hIdx;
  return specifier.slice(0, cut);
}

function resolveChunkRelPath(fromRelPath, specifier) {
  const cleanSpec = stripSpecifierQueryHash(specifier);
  const dir = path.posix.dirname(fromRelPath);
  return path.posix.normalize(dir === "." ? cleanSpec : path.posix.join(dir, cleanSpec));
}

function parseInlineStringOrCall(rhs) {
  const trimmed = rhs.trim();
  // Direct string literal or single-arg helper fn call: fn("..."), a.b("..."), ("...").trim()
  // Require clean expression termination so multi-arg calls (`fn("a", b)`) or binary exprs (`"a" + b`) do not match.
  const directRe =
    /^((?:(?:[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)?)\s*\(\s*|\(\s*)*)([`'"])((?:\\.|(?!\2)[^\\])*)\2((?:\s*\))*(?:\s*\.\s*trim\s*\(\s*\))?)\s*(?:[;,\n\r}\)]|\?\?|\|\||&&|$)/;
  const m = trimmed.match(directRe);
  if (m) {
    const openParens = (m[1].match(/\(/g) || []).length;
    const closeParens = (m[4].match(/\)/g) || []).length;
    const trimClose = /\.trim\s*\(\s*\)/.test(m[4]) ? 1 : 0;
    if (closeParens - trimClose === openParens) {
      const decoded = decodeJsStringLiteral(m[2], m[3]);
      if (decoded !== null) return decoded.trim();
    }
  }
  // Unfolded typeof ternary: typeof X === "undefined" ? ... : fn("...")
  const ternaryRe =
    /^typeof\s+[A-Za-z_$][\w$]*\s*={2,3}\s*['"`]undefined['"`]\s*\?\s*(?:undefined|void\s+0|[`'"]\s*[`'"])\s*:\s*((?:(?:[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)?)\s*\(\s*|\(\s*)*)([`'"])((?:\\.|(?!\2)[^\\])*)\2((?:\s*\))*(?:\s*\.\s*trim\s*\(\s*\))?)\s*(?:[;,\n\r}\)]|\?\?|\|\||&&|$)/;
  const tm = trimmed.match(ternaryRe);
  if (tm) {
    const openParens = (tm[1].match(/\(/g) || []).length;
    const closeParens = (tm[4].match(/\)/g) || []).length;
    const trimClose = /\.trim\s*\(\s*\)/.test(tm[4]) ? 1 : 0;
    if (closeParens - trimClose === openParens) {
      const decoded = decodeJsStringLiteral(tm[2], tm[3]);
      if (decoded !== null) return decoded.trim();
    }
  }
  return null;
}

const DECL_START_KEYWORDS = new Set(["const", "let", "var"]);
const DECL_PREV_PUNCTS = new Set([";", ",", "{", "}"]);

/**
 * Scan `code` up to `beforePos` and collect lexically visible bindings of `varName`
 * (strictly excluding closed inner `{ ... }` blocks, parameter lists `(...)`, brackets `[...]`,
 * strings, comments, regexes, and property assignments `obj.x = ...`).
 *
 * Returns the nearest shadowing binding in the innermost enclosing scope before `beforePos`,
 * or `null` if none exists.
 */
function findNearestInScopeBinding(code, varName, beforePos = code.length) {
  if (!code.includes(varName)) return null;
  let nextBraceId = 1;
  const braceStack = [{ id: 0, depth: 0 }];
  let parenDepth = 0;
  let bracketDepth = 0;
  let prevType = null;
  let prevValue = "";
  let prevEnd = 0;
  let pendingIdent = null;
  const bindings = [];

  scanJsTokens(code, (type, value, start, end) => {
    if (start >= beforePos) return false;

    if (pendingIdent !== null) {
      const candidate = pendingIdent;
      pendingIdent = null;
      if (type === "punct" && value === "=") {
        bindings.push({
          braceId: candidate.braceId,
          braceDepth: candidate.braceDepth,
          index: candidate.start,
          rhsStart: end,
        });
      }
    }

    if (type === "punct") {
      if (value === "{") {
        braceStack.push({ id: nextBraceId++, depth: braceStack.length });
      } else if (value === "}") {
        if (braceStack.length > 1) braceStack.pop();
      } else if (value === "(") {
        parenDepth += 1;
      } else if (value === ")") {
        if (parenDepth > 0) parenDepth -= 1;
      } else if (value === "[") {
        bracketDepth += 1;
      } else if (value === "]") {
        if (bracketDepth > 0) bracketDepth -= 1;
      }
    } else if (type === "ident" && value === varName && parenDepth === 0 && bracketDepth === 0) {
      const prevWasLineBreak =
        prevType !== null &&
        !(prevType === "punct" && (prevValue === "." || prevValue === "?." || prevValue === ":")) &&
        code.slice(prevEnd, start).includes("\n");
      const validPrev =
        prevType === null ||
        (prevType === "ident" && DECL_START_KEYWORDS.has(prevValue)) ||
        (prevType === "punct" && DECL_PREV_PUNCTS.has(prevValue)) ||
        prevWasLineBreak;
      if (validPrev) {
        const currentFrame = braceStack[braceStack.length - 1];
        pendingIdent = {
          braceId: currentFrame.id,
          braceDepth: currentFrame.depth,
          start,
        };
      }
    }

    prevType = type;
    prevValue = value;
    prevEnd = end;
    return true;
  });

  if (bindings.length === 0) return null;
  const openBraceIds = new Set(braceStack.map((frame) => frame.id));
  let nearest = null;
  for (const binding of bindings) {
    if (!openBraceIds.has(binding.braceId)) continue;
    if (
      nearest === null ||
      binding.braceDepth > nearest.braceDepth ||
      (binding.braceDepth === nearest.braceDepth && binding.index > nearest.index)
    ) {
      nearest = binding;
    }
  }
  return nearest;
}

/**
 * Find string value bound to `varName` inside `code` in the enclosing lexical scope at `beforePos`.
 * Supports `const x = fn("...")`, comma declarator chains `,x=fn("...")`,
 * bare string assignments `x="..."`, and alias bindings `x=otherVar`.
 * Strictly refuses to walk past a nearer shadowing declaration or leak out-of-scope bindings.
 */
function findLocalStringBinding(code, varName, { beforePos = code.length, validator = null } = {}) {
  const nearest = findNearestInScopeBinding(code, varName, beforePos);
  if (!nearest) return null;
  const rhsSlice = code.slice(nearest.rhsStart, Math.min(code.length, nearest.rhsStart + 400));
  const strVal = parseInlineStringOrCall(rhsSlice);
  if (strVal !== null) {
    if (!validator || validator(strVal)) {
      return { kind: "string", value: strVal, index: nearest.index };
    }
    return null;
  }
  const aliasMatch = rhsSlice.match(/^\s*([A-Za-z_$][\w$]*)\s*(?:[;,\n\r}\)]|$)/);
  if (
    aliasMatch &&
    aliasMatch[1] !== varName &&
    aliasMatch[1] !== "null" &&
    aliasMatch[1] !== "undefined" &&
    aliasMatch[1] !== "true" &&
    aliasMatch[1] !== "false"
  ) {
    return { kind: "alias", alias: aliasMatch[1], index: nearest.index };
  }
  return null;
}

function findLocalObjectBinding(code, varName, { beforePos = code.length } = {}) {
  const nearest = findNearestInScopeBinding(code, varName, beforePos);
  if (!nearest) return null;
  const rhsSlice = code.slice(nearest.rhsStart, Math.min(code.length, nearest.rhsStart + 400));
  const wsLen = rhsSlice.length - rhsSlice.trimStart().length;
  const trimmed = rhsSlice.slice(wsLen);
  if (trimmed.startsWith("{")) {
    const braceIdx = nearest.rhsStart + wsLen;
    const block = extractBalancedBraces(code, braceIdx);
    if (block) return { kind: "object", objSource: block, index: nearest.index };
    return null;
  }
  if (/^(?:null|undefined|void\s+0)\b(?:\s*(?:[;,\n\r}\)]|$))/.test(trimmed)) {
    return { kind: "null", index: nearest.index };
  }
  const jsonParseMatch = trimmed.match(
    /^JSON\.parse\s*\(\s*([`'"])((?:\\.|(?!\1)[^\\])*)\1\s*\)\s*(?:[;,\n\r}\)]|$)/,
  );
  if (jsonParseMatch) {
    const decoded = decodeJsStringLiteral(jsonParseMatch[1], jsonParseMatch[2]);
    if (decoded !== null) {
      return { kind: "json", jsonText: decoded, index: nearest.index };
    }
  }
  const aliasMatch = trimmed.match(/^([A-Za-z_$][\w$]*)\s*(?:[;,\n\r}\)]|$)/);
  if (
    aliasMatch &&
    aliasMatch[1] !== varName &&
    aliasMatch[1] !== "true" &&
    aliasMatch[1] !== "false"
  ) {
    return { kind: "alias", alias: aliasMatch[1], index: nearest.index };
  }
  return { kind: "other", index: nearest.index };
}

function createChunkResolver(chunks) {
  const byPath = new Map();
  const importCache = new Map();
  const exportCache = new Map();
  for (const c of chunks) {
    byPath.set(c.relPath, c);
  }
  const getImports = (relPath) => {
    if (!importCache.has(relPath)) {
      const c = byPath.get(relPath);
      importCache.set(relPath, c ? parseEsmImports(c.text) : new Map());
    }
    return importCache.get(relPath);
  };
  const getExports = (relPath) => {
    if (!exportCache.has(relPath)) {
      const c = byPath.get(relPath);
      exportCache.set(
        relPath,
        c ? parseEsmExports(c.text) : { localMap: new Map(), reExportMap: new Map(), starExportRels: [] },
      );
    }
    return exportCache.get(relPath);
  };

  function resolveExported(relPath, exportedName, depth = 0, visited = new Set()) {
    if (depth > 16 || !byPath.has(relPath)) return null;
    const visitKey = `${relPath}\0${exportedName}`;
    if (visited.has(visitKey)) return null;
    visited.add(visitKey);
    const { localMap, reExportMap, starExportRels } = getExports(relPath);
    if (localMap.has(exportedName)) {
      return { relPath, localName: localMap.get(exportedName) };
    }
    if (reExportMap.has(exportedName)) {
      const re = reExportMap.get(exportedName);
      const nextPath = resolveChunkRelPath(relPath, re.fromRel);
      return resolveExported(nextPath, re.importedName, depth + 1, visited);
    }
    for (const fromRel of starExportRels) {
      const nextPath = resolveChunkRelPath(relPath, fromRel);
      const found = resolveExported(nextPath, exportedName, depth + 1, visited);
      if (found) return found;
    }
    return null;
  }

  function resolveIdentifierToString(
    relPath,
    identName,
    { beforePos, validator, depth = 0, visited = new Set() } = {},
  ) {
    if (depth > 16) return null;
    const chunk = byPath.get(relPath);
    if (!chunk) return null;
    const effectiveBeforePos = beforePos ?? chunk.text.length;
    const visitKey = `${relPath}\0${identName}\0${effectiveBeforePos}`;
    if (visited.has(visitKey)) return null;
    visited.add(visitKey);

    const imports = getImports(relPath);
    if (imports.has(identName)) {
      const imp = imports.get(identName);
      const targetPath = resolveChunkRelPath(relPath, imp.fromRel);
      const resolved = resolveExported(targetPath, imp.importedName, depth + 1);
      if (resolved) {
        return resolveIdentifierToString(resolved.relPath, resolved.localName, {
          validator,
          depth: depth + 1,
          visited,
        });
      }
    }

    const bound = findLocalStringBinding(chunk.text, identName, {
      beforePos: effectiveBeforePos,
      validator,
    });
    if (!bound) return null;
    if (bound.kind === "string") {
      return { value: bound.value, chunk: relPath };
    }
    if (bound.kind === "alias") {
      return resolveIdentifierToString(relPath, bound.alias, {
        beforePos: bound.index,
        validator,
        depth: depth + 1,
        visited,
      });
    }
    return null;
  }

  function resolveIdentifierToObjectOrNull(
    relPath,
    identName,
    { beforePos, depth = 0, visited = new Set() } = {},
  ) {
    if (depth > 16) return null;
    const chunk = byPath.get(relPath);
    if (!chunk) return null;
    const effectiveBeforePos = beforePos ?? chunk.text.length;
    const visitKey = `${relPath}\0${identName}\0${effectiveBeforePos}`;
    if (visited.has(visitKey)) return null;
    visited.add(visitKey);

    const imports = getImports(relPath);
    if (imports.has(identName)) {
      const imp = imports.get(identName);
      const targetPath = resolveChunkRelPath(relPath, imp.fromRel);
      const resolved = resolveExported(targetPath, imp.importedName, depth + 1);
      if (resolved) {
        return resolveIdentifierToObjectOrNull(resolved.relPath, resolved.localName, {
          depth: depth + 1,
          visited,
        });
      }
    }

    const bound = findLocalObjectBinding(chunk.text, identName, {
      beforePos: effectiveBeforePos,
    });
    if (!bound) return null;
    if (bound.kind === "object") {
      return { kind: "object", objSource: bound.objSource, chunk: relPath, index: bound.index };
    }
    if (bound.kind === "null") {
      return { kind: "null", chunk: relPath, index: bound.index };
    }
    if (bound.kind === "json") {
      return { kind: "json", jsonText: bound.jsonText, chunk: relPath, index: bound.index };
    }
    if (bound.kind === "alias") {
      return resolveIdentifierToObjectOrNull(relPath, bound.alias, {
        beforePos: bound.index,
        depth: depth + 1,
        visited,
      });
    }
    return { kind: "other", chunk: relPath, index: bound.index };
  }

  function resolveIdentifierToObject(relPath, identName, opts = {}) {
    const resolved = resolveIdentifierToObjectOrNull(relPath, identName, opts);
    if (resolved && resolved.kind === "object") {
      return { objSource: resolved.objSource, chunk: resolved.chunk, index: resolved.index };
    }
    return null;
  }

  return { byPath, resolveIdentifierToString, resolveIdentifierToObject, resolveIdentifierToObjectOrNull };
}

function extractPropertyFromObjectLiteral(objSource, propName, resolver, chunkRelPath, beforePos) {
  const escaped = escapeRegExp(propName);
  // Matches `propName: fn("...")`, `propName: "..."`, `"propName": "..."`
  const literalRe = new RegExp(
    `(?:^|[{,\\s])(?:['"\`]${escaped}['"\`]|${escaped})\\s*:\\s*(?:[A-Za-z_$][\\w$]*(?:\\.[A-Za-z_$][\\w$]*)?\\s*\\(\\s*)*([\`'"])((?:\\\\.|(?!\\1)[^\\\\])*)\\1(?:\\s*\\))?`,
  );
  const m = objSource.match(literalRe);
  if (m) {
    const decoded = decodeJsStringLiteral(m[1], m[2]);
    if (decoded !== null) return decoded.trim();
  }
  // Matches `propName: someIdent`
  const identRe = new RegExp(
    `(?:^|[{,\\s])(?:['"\`]${escaped}['"\`]|${escaped})\\s*:\\s*([A-Za-z_$][\\w$]*)\\s*(?:[,}]|$)`,
  );
  const im = objSource.match(identRe);
  if (im && resolver) {
    const resolved = resolver.resolveIdentifierToString(chunkRelPath, im[1], { beforePos });
    if (resolved) return resolved.value;
  }
  // Matches ES6 shorthand `{ propName, ... }`
  const shorthandRe = new RegExp(`(?:^|[{,\\s])(${escaped})\\s*(?:[,}])`);
  const sm = objSource.match(shorthandRe);
  if (sm && resolver) {
    const resolved = resolver.resolveIdentifierToString(chunkRelPath, sm[1], { beforePos });
    if (resolved) return resolved.value;
  }
  return null;
}

/**
 * Tier 1A: Semantic env-binding trace (e.g. hasCloudPublicConfig-*.mjs or merged chunk).
 * Matches `process.env.T3CODE_{RELAY_URL,CLERK_PUBLISHABLE_KEY,CLERK_CLI_OAUTH_CLIENT_ID}`
 * paired with its fallback literal or identifier (`?? var` / `|| var`).
 */
function extractCloudPublicConfigTier1A(chunks, resolver) {
  const result = {
    relayUrl: null,
    clerkPublishableKey: null,
    clerkCliOAuthClientId: null,
  };

  for (const chunk of chunks) {
    const txt = chunk.text;
    if (
      !txt.includes("T3CODE_RELAY_URL") &&
      !txt.includes("T3CODE_CLERK_PUBLISHABLE_KEY") &&
      !txt.includes("T3CODE_CLERK_CLI_OAUTH_CLIENT_ID")
    ) {
      continue;
    }

    // Relay URL fallback: `normalizeSecureRelayUrl(process.env.T3CODE_RELAY_URL ?? "") ?? <ident|literal>`
    if (!result.relayUrl && txt.includes("T3CODE_RELAY_URL")) {
      const m = txt.match(
        /process\.env\.T3CODE_RELAY_URL(?:\s*\?\?\s*[`'"]\s*[`'"])?\s*\)\s*(?:\?\?|\|\|)\s*(?:([`'"])((?:\\.|(?!\1)[^\\])*)\1|([A-Za-z_$][\w$]*))/,
      );
      if (m) {
        if (m[1]) {
          const val = decodeJsStringLiteral(m[1], m[2]);
          if (val && validateRelayUrl(val)) {
            result.relayUrl = { value: normalizeSecureRelayUrl(val), chunk: chunk.relPath, strategy: "tier1a-env-inline" };
          }
        } else if (m[3]) {
          const resolved = resolver.resolveIdentifierToString(chunk.relPath, m[3], {
            beforePos: m.index,
            validator: validateRelayUrl,
          });
          if (resolved && validateRelayUrl(resolved.value)) {
            result.relayUrl = {
              value: normalizeSecureRelayUrl(resolved.value),
              chunk: resolved.chunk,
              strategy: "tier1a-env-binding",
            };
          }
        }
      }
    }

    // Clerk publishable key fallback: `process.env.T3CODE_CLERK_PUBLISHABLE_KEY?.trim() || <ident|literal>`
    if (!result.clerkPublishableKey && txt.includes("T3CODE_CLERK_PUBLISHABLE_KEY")) {
      const m = txt.match(
        /process\.env\.T3CODE_CLERK_PUBLISHABLE_KEY(?:\s*\?\.\s*trim\s*\(\s*\))?\s*(?:\|\||\?\?)\s*(?:([`'"])((?:\\.|(?!\1)[^\\])*)\1|([A-Za-z_$][\w$]*))/,
      );
      if (m) {
        if (m[1]) {
          const val = decodeJsStringLiteral(m[1], m[2]);
          if (val && validateClerkPublishableKey(val)) {
            result.clerkPublishableKey = {
              value: val.trim(),
              chunk: chunk.relPath,
              strategy: "tier1a-env-inline",
            };
          }
        } else if (m[3]) {
          const resolved = resolver.resolveIdentifierToString(chunk.relPath, m[3], {
            beforePos: m.index,
            validator: validateClerkPublishableKey,
          });
          if (resolved && validateClerkPublishableKey(resolved.value)) {
            result.clerkPublishableKey = {
              value: resolved.value,
              chunk: resolved.chunk,
              strategy: "tier1a-env-binding",
            };
          }
        }
      }
    }

    // Clerk CLI OAuth client ID fallback: `process.env.T3CODE_CLERK_CLI_OAUTH_CLIENT_ID?.trim() || <ident|literal>`
    if (!result.clerkCliOAuthClientId && txt.includes("T3CODE_CLERK_CLI_OAUTH_CLIENT_ID")) {
      const m = txt.match(
        /process\.env\.T3CODE_CLERK_CLI_OAUTH_CLIENT_ID(?:\s*\?\.\s*trim\s*\(\s*\))?\s*(?:\|\||\?\?)\s*(?:([`'"])((?:\\.|(?!\1)[^\\])*)\1|([A-Za-z_$][\w$]*))/,
      );
      if (m) {
        if (m[1]) {
          const val = decodeJsStringLiteral(m[1], m[2]);
          if (val && validateClerkCliOAuthClientId(val)) {
            result.clerkCliOAuthClientId = {
              value: val.trim(),
              chunk: chunk.relPath,
              strategy: "tier1a-env-inline",
            };
          }
        } else if (m[3]) {
          const resolved = resolver.resolveIdentifierToString(chunk.relPath, m[3], {
            beforePos: m.index,
            validator: (v) => validateClerkCliOAuthClientId(v) && !v.startsWith("pk_"),
          });
          if (resolved && validateClerkCliOAuthClientId(resolved.value)) {
            result.clerkCliOAuthClientId = {
              value: resolved.value,
              chunk: resolved.chunk,
              strategy: "tier1a-env-binding",
            };
          }
        }
      }
    }
  }

  return result;
}

/**
 * Tier 1B: Follow default parameter bindings on `makeRelayUrlConfig` and
 * `makeCloudCliOAuthConfig` locally or across ESM chunk imports/exports.
 */
function extractCloudPublicConfigTier1B(chunks, resolver) {
  const result = {
    relayUrl: null,
    clerkPublishableKey: null,
    clerkCliOAuthClientId: null,
  };

  for (const chunk of chunks) {
    const txt = chunk.text;

    if (!result.relayUrl && txt.includes("makeRelayUrlConfig")) {
      const m = txt.match(
        /(?:function\s+makeRelayUrlConfig\s*\(|makeRelayUrlConfig\s*=\s*\()\s*[A-Za-z_$][\w$]*\s*=\s*(?:([`'"])((?:\\.|(?!\1)[^\\])*)\1|([A-Za-z_$][\w$]*))\s*\)/,
      );
      if (m) {
        if (m[1]) {
          const val = decodeJsStringLiteral(m[1], m[2]);
          if (val && validateRelayUrl(val)) {
            result.relayUrl = {
              value: normalizeSecureRelayUrl(val),
              chunk: chunk.relPath,
              strategy: "tier1b-makeRelayUrlConfig-inline",
            };
          }
        } else if (m[3]) {
          const resolved = resolver.resolveIdentifierToString(chunk.relPath, m[3], {
            beforePos: m.index,
            validator: validateRelayUrl,
          });
          if (resolved && validateRelayUrl(resolved.value)) {
            result.relayUrl = {
              value: normalizeSecureRelayUrl(resolved.value),
              chunk: resolved.chunk,
              strategy: "tier1b-makeRelayUrlConfig-esm",
            };
          }
        }
      }
    }

    if (
      (!result.clerkPublishableKey || !result.clerkCliOAuthClientId) &&
      txt.includes("makeCloudCliOAuthConfig")
    ) {
      const fnIdx = txt.indexOf("makeCloudCliOAuthConfig");
      const headerSlice = txt.slice(fnIdx, Math.min(txt.length, fnIdx + 400));

      if (!result.clerkPublishableKey) {
        const km = headerSlice.match(
          /clerkPublishableKeyFallback\s*(?::\s*[A-Za-z_$][\w$]*)?\s*=\s*(?:([`'"])((?:\\.|(?!\1)[^\\])*)\1|([A-Za-z_$][\w$]*))/,
        );
        if (km) {
          if (km[1]) {
            const val = decodeJsStringLiteral(km[1], km[2]);
            if (val && validateClerkPublishableKey(val)) {
              result.clerkPublishableKey = {
                value: val.trim(),
                chunk: chunk.relPath,
                strategy: "tier1b-makeCloudCliOAuthConfig-inline",
              };
            }
          } else if (km[3]) {
            const resolved = resolver.resolveIdentifierToString(chunk.relPath, km[3], {
              beforePos: fnIdx,
              validator: validateClerkPublishableKey,
            });
            if (resolved && validateClerkPublishableKey(resolved.value)) {
              result.clerkPublishableKey = {
                value: resolved.value,
                chunk: resolved.chunk,
                strategy: "tier1b-makeCloudCliOAuthConfig-esm",
              };
            }
          }
        }
      }

      if (!result.clerkCliOAuthClientId) {
        const cm = headerSlice.match(
          /clerkCliOAuthClientIdFallback\s*(?::\s*[A-Za-z_$][\w$]*)?\s*=\s*(?:([`'"])((?:\\.|(?!\1)[^\\])*)\1|([A-Za-z_$][\w$]*))/,
        );
        if (cm) {
          if (cm[1]) {
            const val = decodeJsStringLiteral(cm[1], cm[2]);
            if (val && validateClerkCliOAuthClientId(val)) {
              result.clerkCliOAuthClientId = {
                value: val.trim(),
                chunk: chunk.relPath,
                strategy: "tier1b-makeCloudCliOAuthConfig-inline",
              };
            }
          } else if (cm[3]) {
            const resolved = resolver.resolveIdentifierToString(chunk.relPath, cm[3], {
              beforePos: fnIdx,
              validator: (v) => validateClerkCliOAuthClientId(v) && !v.startsWith("pk_"),
            });
            if (resolved && validateClerkCliOAuthClientId(resolved.value)) {
              result.clerkCliOAuthClientId = {
                value: resolved.value,
                chunk: resolved.chunk,
                strategy: "tier1b-makeCloudCliOAuthConfig-esm",
              };
            }
          }
        }
      }
    }
  }

  return result;
}

/**
 * Tier 1C: Legacy fallback for pre-109b4f4f single-chunk layouts or heavily simplified chunks
 * containing `normalizeSecureRelayUrl("https://...")` and `readBuildTimeValue("...")`.
 *
 * Strictly scoped: never falls back across chunks when `clerkPublishableKey` is absent from a
 * chunk, requires explicit semantic linkage or exact directly-paired `readBuildTimeValue` variable
 * declarations, excludes object literal properties (e.g. OTLP `{tracesDataset: ...}`), and
 * rejects ambiguous candidates.
 */
function extractCloudPublicConfigTier1C(chunks) {
  const result = {
    relayUrl: null,
    clerkPublishableKey: null,
    clerkCliOAuthClientId: null,
    ambiguousClerkCliOAuthClientIds: null,
  };

  const relayCandidates = new Map();
  const pkCandidates = new Map();

  for (const chunk of chunks) {
    const txt = chunk.text;
    if (!txt.includes("readBuildTimeValue") && !txt.includes("normalizeSecureRelayUrl")) continue;

    const tokens = tokenizeJs(txt);
    for (let i = 0; i < tokens.length; i += 1) {
      const tok = tokens[i];
      if (tok.type !== "ident") continue;

      // `normalizeSecureRelayUrl("https://...")`
      if (
        tok.value === "normalizeSecureRelayUrl" &&
        tokens[i + 1]?.type === "punct" &&
        tokens[i + 1].value === "(" &&
        (tokens[i + 2]?.type === "string" || tokens[i + 2]?.type === "template_no_sub") &&
        tokens[i + 3]?.type === "punct" &&
        tokens[i + 3].value === ")"
      ) {
        const val = decodeTokenString(tokens[i + 2].type, tokens[i + 2].value, tokens[i + 2].quote);
        const normalized = val ? normalizeSecureRelayUrl(val) : null;
        if (normalized && !relayCandidates.has(normalized)) {
          relayCandidates.set(normalized, {
            value: normalized,
            chunk: chunk.relPath,
            strategy: "tier1c-normalizeSecureRelayUrl",
          });
        }
        continue;
      }

      // `readBuildTimeValue("...")`
      if (
        tok.value === "readBuildTimeValue" &&
        tokens[i + 1]?.type === "punct" &&
        tokens[i + 1].value === "(" &&
        (tokens[i + 2]?.type === "string" || tokens[i + 2]?.type === "template_no_sub") &&
        tokens[i + 3]?.type === "punct" &&
        tokens[i + 3].value === ")"
      ) {
        const val = decodeTokenString(
          tokens[i + 2].type,
          tokens[i + 2].value,
          tokens[i + 2].quote,
        )?.trim();
        if (val && validateClerkPublishableKey(val) && !pkCandidates.has(val)) {
          pkCandidates.set(val, {
            value: val,
            chunk: chunk.relPath,
            strategy: "tier1c-readBuildTimeValue",
            tokenIdx: i,
          });
        }
      }
    }
  }

  if (relayCandidates.size === 1) {
    result.relayUrl = [...relayCandidates.values()][0];
  }
  if (pkCandidates.size === 1) {
    const pkHit = [...pkCandidates.values()][0];
    result.clerkPublishableKey = {
      value: pkHit.value,
      chunk: pkHit.chunk,
      strategy: pkHit.strategy,
    };

    // Only search the EXACT chunk where `readBuildTimeValue(clerkPublishableKey)` resides —
    // never perform cross-chunk fallback when `pk` is absent from another chunk.
    const pkChunk = chunks.find((c) => c.relPath === pkHit.chunk);
    if (pkChunk) {
      const txt = pkChunk.text;
      const tokens = tokenizeJs(txt);
      const hasSemanticChunkAnchor =
        pkChunk.relPath.includes("hasCloudPublicConfig") ||
        tokens.some((tok, idx) => {
          if (tok.type === "ident") {
            return (
              tok.value === "T3CODE_CLERK_CLI_OAUTH_CLIENT_ID" ||
              tok.value === "makeCloudCliOAuthConfig" ||
              tok.value === "clerkCliOAuthClientIdFallback" ||
              tok.value === "hasCloudPublicConfig"
            );
          }
          if (
            (tok.type === "string" || tok.type === "template_no_sub") &&
            tokens[idx - 1]?.type === "punct" &&
            tokens[idx - 1].value === "[" &&
            tokens[idx + 1]?.type === "punct" &&
            tokens[idx + 1].value === "]"
          ) {
            const decoded = decodeTokenString(tok.type, tok.value, tok.quote);
            return decoded === "T3CODE_CLERK_CLI_OAUTH_CLIENT_ID";
          }
          return false;
        });

      // Collect all variable-bound `ident = readBuildTimeValue("...")` calls (explicitly
      // excluding object literal properties like `tracesDataset: readBuildTimeValue("...")`)
      // while tracking both braceDepth and exact enclosing lexical scope ID (block/function/
      // arrow/parameter scope stack) so sibling functions at equal brace depth never mix.
      let braceDepth = 0;
      let nextScopeId = 1;
      const scopeStack = [{ id: 0, kind: "module", braceDepth: 0 }];
      const callBindings = [];
      let pkBindingIdx = -1;

      for (let i = 0; i < tokens.length; i += 1) {
        while (
          scopeStack.length > 1 &&
          scopeStack[scopeStack.length - 1].endIdx !== undefined &&
          i >= scopeStack[scopeStack.length - 1].endIdx
        ) {
          scopeStack.pop();
        }

        const tok = tokens[i];
        if (tok.type === "punct") {
          if (tok.value === "{") {
            braceDepth += 1;
            scopeStack.push({ id: nextScopeId++, kind: "brace", braceDepth });
          } else if (tok.value === "}") {
            if (braceDepth > 0) braceDepth -= 1;
            for (let s = scopeStack.length - 1; s >= 1; s -= 1) {
              if (scopeStack[s].kind === "brace") {
                scopeStack.splice(s);
                break;
              }
            }
          } else if (tok.value === "(") {
            const prev1 = i > 0 ? tokens[i - 1] : null;
            const prev2 = i > 1 ? tokens[i - 2] : null;
            const prev3 = i > 2 ? tokens[i - 3] : null;
            const isFnKeywordParams =
              (prev1?.type === "ident" &&
                (prev1.value === "function" || prev1.value === "for" || prev1.value === "catch")) ||
              (prev1?.type === "punct" &&
                prev1.value === "*" &&
                prev2?.type === "ident" &&
                prev2.value === "function") ||
              (prev1?.type === "ident" && prev2?.type === "ident" && prev2.value === "function") ||
              (prev1?.type === "ident" &&
                prev2?.type === "punct" &&
                prev2.value === "*" &&
                prev3?.type === "ident" &&
                prev3.value === "function");
            const closeParen = findMatchingCloser(tokens, i, "(", ")");
            if (closeParen !== -1) {
              const afterParen = tokens[closeParen + 1];
              const isArrowParams = afterParen?.type === "punct" && afterParen.value === "=>";
              const isMethodParams =
                !isFnKeywordParams &&
                prev1?.type === "ident" &&
                !CONDITION_KEYWORDS.has(prev1.value) &&
                prev1.value !== "switch" &&
                afterParen?.type === "punct" &&
                afterParen.value === "{";
              if (isFnKeywordParams || isArrowParams || isMethodParams) {
                scopeStack.push({
                  id: nextScopeId++,
                  kind: "params",
                  braceDepth,
                  endIdx: closeParen + 1,
                });
              }
            }
          } else if (tok.value === "=>") {
            if (!(tokens[i + 1]?.type === "punct" && tokens[i + 1].value === "{")) {
              const exprEnd = findExprEnd(tokens, i + 1, { stopAtComma: true });
              if (exprEnd > i + 1) {
                scopeStack.push({
                  id: nextScopeId++,
                  kind: "arrow-expr",
                  braceDepth,
                  endIdx: exprEnd,
                });
              }
            }
          }
          continue;
        }
        if (
          tok.type === "ident" &&
          tok.value === "readBuildTimeValue" &&
          tokens[i + 1]?.type === "punct" &&
          tokens[i + 1].value === "(" &&
          (tokens[i + 2]?.type === "string" || tokens[i + 2]?.type === "template_no_sub") &&
          tokens[i + 3]?.type === "punct" &&
          tokens[i + 3].value === ")"
        ) {
          // Require `ident = readBuildTimeValue(...)` (NOT `prop: readBuildTimeValue(...)`)
          const eqTok = tokens[i - 1];
          const lhsTok = tokens[i - 2];
          if (!eqTok || eqTok.type !== "punct" || eqTok.value !== "=" || !lhsTok || lhsTok.type !== "ident") {
            continue;
          }
          const prevBeforeLhs = tokens[i - 3];
          if (prevBeforeLhs && prevBeforeLhs.type === "punct" && (prevBeforeLhs.value === "." || prevBeforeLhs.value === "?.")) {
            continue;
          }
          const decoded = decodeTokenString(
            tokens[i + 2].type,
            tokens[i + 2].value,
            tokens[i + 2].quote,
          )?.trim();
          if (!decoded) continue;
          const entry = {
            varName: lhsTok.value,
            value: decoded,
            braceDepth,
            scopeId: scopeStack[scopeStack.length - 1].id,
            lhsTokIdx: i - 2,
            endTokIdx: i + 3,
          };
          if (decoded === pkHit.value) {
            pkBindingIdx = callBindings.length;
          }
          callBindings.push(entry);
        }
      }

      if (pkBindingIdx !== -1) {
        const pkBinding = callBindings[pkBindingIdx];

        // Check whether two `ident = readBuildTimeValue(...)` bindings are directly paired
        // (consecutive declarations separated only by `,` or `;` plus optional `const`/`let`/`var`).
        const isDirectlyPaired = (a, b) => {
          const first = a.lhsTokIdx < b.lhsTokIdx ? a : b;
          const second = a.lhsTokIdx < b.lhsTokIdx ? b : a;
          if (first.braceDepth !== second.braceDepth || first.scopeId !== second.scopeId) return false;
          for (let k = first.endTokIdx + 1; k < second.lhsTokIdx; k += 1) {
            const between = tokens[k];
            if (between.type === "punct" && (between.value === "," || between.value === ";")) {
              continue;
            }
            if (between.type === "ident" && DECL_START_KEYWORDS.has(between.value)) {
              continue;
            }
            return false;
          }
          return true;
        };

        const isValidOAuthCandidate = (val) =>
          val !== pkHit.value &&
          !val.startsWith("http://") &&
          !val.startsWith("https://") &&
          !val.startsWith("pk_") &&
          validateClerkCliOAuthClientId(val);

        const candidateValues = new Set();
        for (let idx = 0; idx < callBindings.length; idx += 1) {
          if (idx === pkBindingIdx) continue;
          const binding = callBindings[idx];
          if (binding.braceDepth !== pkBinding.braceDepth || binding.scopeId !== pkBinding.scopeId) continue;
          if (!isValidOAuthCandidate(binding.value)) continue;
          const paired = isDirectlyPaired(pkBinding, binding);
          if (paired || hasSemanticChunkAnchor) {
            candidateValues.add(binding.value);
          }
        }

        if (candidateValues.size === 1) {
          result.clerkCliOAuthClientId = {
            value: [...candidateValues][0],
            chunk: pkChunk.relPath,
            strategy: "tier1c-readBuildTimeValue",
          };
        } else if (candidateValues.size > 1) {
          result.ambiguousClerkCliOAuthClientIds = [...candidateValues].sort();
        }
      }
    }
  }

  return result;
}

/**
 * Extract OTLP relay-client tracing constants `{ tracesUrl, tracesDataset, tracesToken }`.
 * Works with aliased `readBuildTimeValue` (e.g. `Er(...)`), unaliased `readBuildTimeValue(...)`,
 * completely inlined string literals, and arbitrary property order.
 */
function extractOtlpTracingConfig(chunks, resolver) {
  const otlpReferencedInBundle = chunks.some((c) =>
    c.text.includes("T3CODE_RELAY_CLIENT_OTLP_TRACES_URL"),
  );
  const otlpTracingKeysPresent = chunks.some(
    (c) =>
      c.text.includes("tracesUrl") &&
      c.text.includes("tracesDataset") &&
      c.text.includes("tracesToken"),
  );

  // Pass 1: anchor via `resolveRelayClientTracingConfig`'s fallback parameter
  for (const chunk of chunks) {
    const txt = chunk.text;
    if (!txt.includes("resolveRelayClientTracingConfig")) continue;
    const fnMatch = txt.match(
      /(?:function\s+resolveRelayClientTracingConfig\s*\(|resolveRelayClientTracingConfig\s*=\s*\()\s*[^,)]+,\s*[A-Za-z_$][\w$]*\s*=\s*([A-Za-z_$][\w$]*)\s*\)/,
    );
    if (fnMatch) {
      const obj = resolver.resolveIdentifierToObject(chunk.relPath, fnMatch[1], {
        beforePos: fnMatch.index,
      });
      if (
        obj &&
        obj.objSource.includes("tracesUrl") &&
        obj.objSource.includes("tracesDataset") &&
        obj.objSource.includes("tracesToken")
      ) {
        const tracesUrl = extractPropertyFromObjectLiteral(
          obj.objSource,
          "tracesUrl",
          resolver,
          obj.chunk,
          obj.index,
        );
        const tracesDataset = extractPropertyFromObjectLiteral(
          obj.objSource,
          "tracesDataset",
          resolver,
          obj.chunk,
          obj.index,
        );
        const tracesToken = extractPropertyFromObjectLiteral(
          obj.objSource,
          "tracesToken",
          resolver,
          obj.chunk,
          obj.index,
        );
        if (tracesUrl !== null && tracesDataset !== null && tracesToken !== null) {
          return {
            found: true,
            otlpReferencedInBundle,
            otlpTracingKeysPresent,
            otlpTracesUrl: tracesUrl,
            otlpTracesDataset: tracesDataset,
            otlpTracesToken: tracesToken,
            chunk: obj.chunk,
            strategy: "otlp-resolveRelayClientTracingConfig-fallback",
          };
        }
      }
    }
  }

  // Pass 2: scan chunks (preferring chunks mentioning T3CODE_RELAY_CLIENT_OTLP_TRACES_URL)
  // for any object literal containing all 3 keys `tracesUrl`, `tracesDataset`, `tracesToken`
  // where values are string literals or helper-wrapped string literals (not the runtime return object).
  const orderedChunks = [
    ...chunks.filter((c) => c.text.includes("T3CODE_RELAY_CLIENT_OTLP_TRACES_URL")),
    ...chunks.filter((c) => !c.text.includes("T3CODE_RELAY_CLIENT_OTLP_TRACES_URL")),
  ];
  for (const chunk of orderedChunks) {
    const txt = chunk.text;
    if (!txt.includes("tracesUrl") || !txt.includes("tracesDataset") || !txt.includes("tracesToken")) {
      continue;
    }
    const propRe = /\b(?:tracesUrl|tracesDataset|tracesToken)\s*:/g;
    let pm;
    while ((pm = propRe.exec(txt)) !== null) {
      // Walk backward to nearest `{`
      const openBrace = txt.lastIndexOf("{", pm.index);
      if (openBrace === -1 || pm.index - openBrace > 300) continue;
      const block = extractBalancedBraces(txt, openBrace);
      if (
        !block ||
        block.length > 2000 ||
        !block.includes("tracesUrl") ||
        !block.includes("tracesDataset") ||
        !block.includes("tracesToken")
      ) {
        continue;
      }
      // Must contain at least one quoted literal (skip runtime `{tracesUrl:a,tracesDataset:r,tracesToken:i}`)
      if (!/[`'"]/.test(block)) continue;
      const tracesUrl = extractPropertyFromObjectLiteral(
        block,
        "tracesUrl",
        resolver,
        chunk.relPath,
        openBrace,
      );
      const tracesDataset = extractPropertyFromObjectLiteral(
        block,
        "tracesDataset",
        resolver,
        chunk.relPath,
        openBrace,
      );
      const tracesToken = extractPropertyFromObjectLiteral(
        block,
        "tracesToken",
        resolver,
        chunk.relPath,
        openBrace,
      );
      if (tracesUrl !== null && tracesDataset !== null && tracesToken !== null) {
        return {
          found: true,
          otlpReferencedInBundle,
          otlpTracingKeysPresent,
          otlpTracesUrl: tracesUrl,
          otlpTracesDataset: tracesDataset,
          otlpTracesToken: tracesToken,
          chunk: chunk.relPath,
          strategy: "otlp-object-literal-scan",
        };
      }
    }
  }

  return {
    found: false,
    otlpReferencedInBundle,
    otlpTracingKeysPresent,
    otlpTracesUrl: "",
    otlpTracesDataset: "",
    otlpTracesToken: "",
    chunk: null,
    strategy: null,
  };
}

const BUILD_CHANNEL_VALUES = new Set(["nightly", "latest", "dev"]);
const TELEMETRY_CHANNEL_VALUES = new Set(["stable", "nightly", "preview", "dev"]);

function extractChannelsFromChunks(chunks, resolver) {
  let buildChannel = null;
  let telemetryChannel = null;

  for (const chunk of chunks) {
    const txt = chunk.text;
    const needsBuild = !buildChannel && txt.includes("resolveLoopbackAuthorizationStage");
    const needsTelemetry =
      !telemetryChannel &&
      txt.includes("releaseResourceAttributes") &&
      txt.includes("t3code.release.channel");
    if (!needsBuild && !needsTelemetry) continue;

    // Tokenize so comment-only text (and string literals for buildChannel) cannot spoof channels.
    const tokens = tokenizeJs(txt);

    if (needsBuild) {
      for (let i = 0; i < tokens.length; i += 1) {
        if (
          tokens[i].type === "ident" &&
          tokens[i].value === "function" &&
          tokens[i + 1]?.type === "ident" &&
          tokens[i + 1].value === "resolveLoopbackAuthorizationStage" &&
          tokens[i + 2]?.type === "punct" &&
          tokens[i + 2].value === "("
        ) {
          const closeParen = findMatchingCloser(tokens, i + 2, "(", ")");
          if (
            closeParen !== -1 &&
            tokens[closeParen + 1]?.type === "punct" &&
            tokens[closeParen + 1].value === "{" &&
            tokens[closeParen + 2]?.type === "ident" &&
            tokens[closeParen + 2].value === "return"
          ) {
            const retTok = tokens[closeParen + 3];
            if (retTok && (retTok.type === "string" || retTok.type === "template_no_sub")) {
              const afterRet = tokens[closeParen + 4];
              const closesCleanly =
                (afterRet?.type === "punct" && afterRet.value === "}") ||
                (afterRet?.type === "punct" &&
                  afterRet.value === ";" &&
                  tokens[closeParen + 5]?.type === "punct" &&
                  tokens[closeParen + 5].value === "}");
              if (closesCleanly) {
                const decoded = decodeTokenString(retTok.type, retTok.value, retTok.quote);
                if (decoded && BUILD_CHANNEL_VALUES.has(decoded)) {
                  buildChannel = {
                    value: decoded,
                    chunk: chunk.relPath,
                    strategy: "resolveLoopbackAuthorizationStage",
                  };
                  break;
                }
              }
            }
          }
        }
      }
    }

    if (needsTelemetry) {
      const hasChannelAttrToken = tokens.some(
        (t) =>
          (t.type === "string" || t.type === "template_no_sub") &&
          decodeTokenString(t.type, t.value, t.quote) === "t3code.release.channel",
      );
      if (hasChannelAttrToken) {
        for (let i = 0; i < tokens.length; i += 1) {
          if (
            tokens[i].type === "punct" &&
            tokens[i].value === "..." &&
            tokens[i + 1]?.type === "ident" &&
            tokens[i + 1].value === "releaseResourceAttributes" &&
            tokens[i + 2]?.type === "punct" &&
            tokens[i + 2].value === "(" &&
            tokens[i + 4]?.type === "punct" &&
            tokens[i + 4].value === ","
          ) {
            const argTok = tokens[i + 3];
            if (argTok.type === "string" || argTok.type === "template_no_sub") {
              const decoded = decodeTokenString(argTok.type, argTok.value, argTok.quote);
              if (decoded && TELEMETRY_CHANNEL_VALUES.has(decoded)) {
                telemetryChannel = {
                  value: decoded,
                  chunk: chunk.relPath,
                  strategy: "releaseResourceAttributes-inline",
                };
                break;
              }
            } else if (argTok.type === "ident") {
              const resolved = resolver.resolveIdentifierToString(chunk.relPath, argTok.value, {
                beforePos: tokens[i].start,
                validator: (v) => TELEMETRY_CHANNEL_VALUES.has(v),
              });
              if (resolved) {
                telemetryChannel = {
                  value: resolved.value,
                  chunk: resolved.chunk,
                  strategy: "releaseResourceAttributes-binding",
                };
                break;
              }
            }
          }
        }
      }
    }
  }

  return { buildChannel, telemetryChannel };
}

function parseConnectConfigObjectFields(objSource, resolver, chunkRelPath, beforePos) {
  const clerkPublishableKey = extractPropertyFromObjectLiteral(
    objSource,
    "clerkPublishableKey",
    resolver,
    chunkRelPath,
    beforePos,
  );
  const clerkJwtTemplate = extractPropertyFromObjectLiteral(
    objSource,
    "clerkJwtTemplate",
    resolver,
    chunkRelPath,
    beforePos,
  );
  const relayUrl = extractPropertyFromObjectLiteral(
    objSource,
    "relayUrl",
    resolver,
    chunkRelPath,
    beforePos,
  );
  if (clerkPublishableKey && clerkJwtTemplate && relayUrl) {
    return {
      clerkPublishableKey,
      clerkJwtTemplate,
      relayUrl: normalizeSecureRelayUrl(relayUrl) ?? relayUrl,
    };
  }
  return null;
}

function parseConnectConfigJson(jsonText) {
  try {
    const parsed = JSON.parse(jsonText);
    if (parsed === null) return { status: "explicit-null" };
    if (
      parsed &&
      typeof parsed === "object" &&
      typeof parsed.clerkPublishableKey === "string" &&
      typeof parsed.clerkJwtTemplate === "string" &&
      typeof parsed.relayUrl === "string" &&
      parsed.clerkPublishableKey.trim() &&
      parsed.clerkJwtTemplate.trim() &&
      parsed.relayUrl.trim()
    ) {
      const relay = parsed.relayUrl.trim();
      return {
        status: "extracted",
        connectConfig: {
          clerkPublishableKey: parsed.clerkPublishableKey.trim(),
          clerkJwtTemplate: parsed.clerkJwtTemplate.trim(),
          relayUrl: normalizeSecureRelayUrl(relay) ?? relay,
        },
      };
    }
  } catch {
    // Fall through to unextractable
  }
  return null;
}

function extractDesktopPreloadConnectConfig(desktopPreloadTxt) {
  if (!desktopPreloadTxt) {
    return { status: "missing", found: false, connectConfig: null, reason: "preload source empty" };
  }
  if (!desktopPreloadTxt.includes("connectConfig")) {
    return {
      status: "missing",
      found: false,
      connectConfig: null,
      reason: "connectConfig property not found",
    };
  }

  const preloadRelPath = "apps/desktop/dist-electron/preload.cjs";
  const resolver = createChunkResolver([{ relPath: preloadRelPath, text: desktopPreloadTxt }]);
  const tokens = tokenizeJs(desktopPreloadTxt);

  let explicitNullSeen = false;
  let unextractableReason = null;

  for (let i = 0; i < tokens.length; i += 1) {
    const tok = tokens[i];
    const isConnectConfigKey =
      (tok.type === "ident" && tok.value === "connectConfig") ||
      ((tok.type === "string" || tok.type === "template_no_sub") &&
        decodeTokenString(tok.type, tok.value, tok.quote) === "connectConfig");
    if (!isConnectConfigKey) continue;

    const prev = i > 0 ? tokens[i - 1] : null;
    const isObjectPropStart =
      prev !== null && prev.type === "punct" && (prev.value === "{" || prev.value === ",");
    const isSnippetPropStart = prev === null;

    const next = tokens[i + 1];
    if (!next) continue;

    // ES6 shorthand `{ connectConfig }` or `{ connectConfig, ... }`
    if (
      isObjectPropStart &&
      tok.type === "ident" &&
      next.type === "punct" &&
      (next.value === "," || next.value === "}")
    ) {
      const resolved = resolver.resolveIdentifierToObjectOrNull(preloadRelPath, "connectConfig", {
        beforePos: tok.start,
      });
      if (resolved?.kind === "object") {
        const fields = parseConnectConfigObjectFields(
          resolved.objSource,
          resolver,
          resolved.chunk,
          resolved.index,
        );
        if (fields) {
          return {
            status: "extracted",
            found: true,
            connectConfig: fields,
            strategy: "desktop-preload-connectConfig-shorthand",
          };
        }
        unextractableReason =
          'shorthand identifier "connectConfig" resolved to an object missing required fields (clerkPublishableKey, clerkJwtTemplate, relayUrl)';
      } else if (resolved?.kind === "json") {
        const fromJson = parseConnectConfigJson(resolved.jsonText);
        if (fromJson?.status === "extracted") {
          return {
            status: "extracted",
            found: true,
            connectConfig: fromJson.connectConfig,
            strategy: "desktop-preload-connectConfig-json",
          };
        }
        if (fromJson?.status === "explicit-null") {
          explicitNullSeen = true;
        } else {
          unextractableReason = 'shorthand identifier "connectConfig" JSON.parse payload could not be extracted';
        }
      } else if (resolved?.kind === "null") {
        explicitNullSeen = true;
      } else {
        unextractableReason =
          'shorthand identifier "connectConfig" could not be resolved to an object literal or null';
      }
      continue;
    }

    if ((!isObjectPropStart && !isSnippetPropStart) || next.type !== "punct" || next.value !== ":") {
      continue;
    }
    const valTok = tokens[i + 2];
    if (!valTok) continue;

    // `connectConfig: { ... }`
    if (valTok.type === "punct" && valTok.value === "{") {
      const block = extractBalancedBraces(desktopPreloadTxt, valTok.start);
      if (block) {
        const fields = parseConnectConfigObjectFields(block, resolver, preloadRelPath, valTok.start);
        if (fields) {
          return {
            status: "extracted",
            found: true,
            connectConfig: fields,
            strategy: "desktop-preload-connectConfig",
          };
        }
        unextractableReason =
          "inline connectConfig object is missing required fields (clerkPublishableKey, clerkJwtTemplate, relayUrl)";
      } else {
        unextractableReason = "inline connectConfig object literal has unbalanced braces";
      }
      continue;
    }

    // `connectConfig: null` / `undefined` / `void 0`
    const afterVal = tokens[i + 3];
    const valEndsProp = !afterVal || (afterVal.type === "punct" && (afterVal.value === "," || afterVal.value === "}"));
    if (
      valTok.type === "ident" &&
      (valTok.value === "null" || valTok.value === "undefined") &&
      valEndsProp
    ) {
      explicitNullSeen = true;
      continue;
    }
    if (
      valTok.type === "ident" &&
      valTok.value === "void" &&
      tokens[i + 3]?.type === "number" &&
      tokens[i + 3].value === "0" &&
      (!tokens[i + 4] || (tokens[i + 4].type === "punct" && (tokens[i + 4].value === "," || tokens[i + 4].value === "}")))
    ) {
      explicitNullSeen = true;
      continue;
    }

    // `connectConfig: JSON.parse("...")`
    if (
      valTok.type === "ident" &&
      valTok.value === "JSON" &&
      tokens[i + 3]?.type === "punct" &&
      tokens[i + 3].value === "." &&
      tokens[i + 4]?.type === "ident" &&
      tokens[i + 4].value === "parse" &&
      tokens[i + 5]?.type === "punct" &&
      tokens[i + 5].value === "(" &&
      (tokens[i + 6]?.type === "string" || tokens[i + 6]?.type === "template_no_sub") &&
      tokens[i + 7]?.type === "punct" &&
      tokens[i + 7].value === ")"
    ) {
      const jsonText = decodeTokenString(tokens[i + 6].type, tokens[i + 6].value, tokens[i + 6].quote);
      const fromJson = jsonText ? parseConnectConfigJson(jsonText) : null;
      if (fromJson?.status === "extracted") {
        return {
          status: "extracted",
          found: true,
          connectConfig: fromJson.connectConfig,
          strategy: "desktop-preload-connectConfig-json",
        };
      }
      if (fromJson?.status === "explicit-null") {
        explicitNullSeen = true;
      } else {
        unextractableReason = "connectConfig JSON.parse(...) payload could not be extracted";
      }
      continue;
    }

    // `connectConfig: someIdent`
    if (valTok.type === "ident" && valEndsProp) {
      const resolved = resolver.resolveIdentifierToObjectOrNull(preloadRelPath, valTok.value, {
        beforePos: valTok.start,
      });
      if (resolved?.kind === "object") {
        const fields = parseConnectConfigObjectFields(
          resolved.objSource,
          resolver,
          resolved.chunk,
          resolved.index,
        );
        if (fields) {
          return {
            status: "extracted",
            found: true,
            connectConfig: fields,
            strategy: "desktop-preload-connectConfig-binding",
          };
        }
        unextractableReason = `identifier "${valTok.value}" resolved to an object missing required fields (clerkPublishableKey, clerkJwtTemplate, relayUrl)`;
      } else if (resolved?.kind === "json") {
        const fromJson = parseConnectConfigJson(resolved.jsonText);
        if (fromJson?.status === "extracted") {
          return {
            status: "extracted",
            found: true,
            connectConfig: fromJson.connectConfig,
            strategy: "desktop-preload-connectConfig-json",
          };
        }
        if (fromJson?.status === "explicit-null") {
          explicitNullSeen = true;
        } else {
          unextractableReason = `identifier "${valTok.value}" JSON.parse payload could not be extracted`;
        }
      } else if (resolved?.kind === "null") {
        explicitNullSeen = true;
      } else {
        unextractableReason = `identifier "${valTok.value}" could not be resolved to an object literal or null`;
      }
      continue;
    }

    // Any other non-null expression (e.g., `connectConfig: buildConnectConfig()` or ternary)
    unextractableReason = `non-null connectConfig expression starting with "${valTok.value}" could not be statically extracted`;
  }

  if (unextractableReason) {
    return {
      status: "unextractable",
      found: false,
      connectConfig: null,
      reason: unextractableReason,
    };
  }
  if (explicitNullSeen) {
    return { status: "explicit-null", found: true, connectConfig: null, reason: null };
  }
  return {
    status: "missing",
    found: false,
    connectConfig: null,
    reason: "connectConfig property not found",
  };
}

function extractDesktopMainClerkKey(desktopMainTxt) {
  if (!desktopMainTxt) return null;
  const m = desktopMainTxt.match(
    /resolveDesktopClerkFrontendApiHostname\(\s*([`'"])(pk_(?:live|test)_[^`'"]+)\1\s*\)/,
  );
  if (m && validateClerkPublishableKey(m[2])) {
    return m[2];
  }
  return null;
}

function pickAgreedField(name, ...candidates) {
  const present = candidates.filter((c) => c && typeof c.value === "string" && c.value.length > 0);
  if (present.length === 0) return null;
  const first = present[0];
  for (let i = 1; i < present.length; i += 1) {
    if (present[i].value !== first.value) {
      throw new Error(
        `Conflicting ${name} values extracted across strategies: ` +
          `${first.strategy} (${first.chunk}) !== ${present[i].strategy} (${present[i].chunk})`,
      );
    }
  }
  return first;
}

/**
 * Pure extraction & cross-validation over an array of `{ relPath, text }` server chunks.
 */
export function extractBuildConfigFromServerChunks(
  chunks,
  { desktopMainTxt = null, desktopPreloadTxt = null, packageJson = null } = {},
) {
  if (!Array.isArray(chunks) || chunks.length === 0) {
    throw new Error("No server bundle chunks provided for build-config extraction");
  }

  const resolver = createChunkResolver(chunks);
  const warnings = [];

  const t1a = extractCloudPublicConfigTier1A(chunks, resolver);
  const t1b = extractCloudPublicConfigTier1B(chunks, resolver);
  const t1c = extractCloudPublicConfigTier1C(chunks);

  const relayPick = pickAgreedField("relayUrl", t1a.relayUrl, t1b.relayUrl, t1c.relayUrl);
  const clerkKeyPick = pickAgreedField(
    "clerkPublishableKey",
    t1a.clerkPublishableKey,
    t1b.clerkPublishableKey,
    t1c.clerkPublishableKey,
  );
  const clerkClientPick = pickAgreedField(
    "clerkCliOAuthClientId",
    t1a.clerkCliOAuthClientId,
    t1b.clerkCliOAuthClientId,
    t1c.clerkCliOAuthClientId,
  );

  const relayUrl = relayPick?.value ?? "";
  const clerkPublishableKey = clerkKeyPick?.value ?? "";
  const clerkCliOAuthClientId = clerkClientPick?.value ?? "";

  if (!relayUrl || !validateRelayUrl(relayUrl)) {
    throw new Error(
      `Failed to extract valid T3CODE_RELAY_URL across ${chunks.length} server chunks`,
    );
  }
  if (!clerkPublishableKey || !validateClerkPublishableKey(clerkPublishableKey)) {
    throw new Error(
      `Failed to extract valid T3CODE_CLERK_PUBLISHABLE_KEY across ${chunks.length} server chunks`,
    );
  }
  if (!clerkCliOAuthClientId || !validateClerkCliOAuthClientId(clerkCliOAuthClientId)) {
    const ambiguityDetail = t1c.ambiguousClerkCliOAuthClientIds
      ? ` (rejected ${t1c.ambiguousClerkCliOAuthClientIds.length} ambiguous Tier 1C candidates)`
      : "";
    throw new Error(
      `Failed to extract valid T3CODE_CLERK_CLI_OAUTH_CLIENT_ID across ${chunks.length} server chunks${ambiguityDetail}`,
    );
  }

  // OTLP tracing extraction (fail closed if referenced in bundle but missing or partial!)
  const otlp = extractOtlpTracingConfig(chunks, resolver);
  if (otlp.otlpReferencedInBundle && !otlp.found) {
    throw new Error(
      "Bundle references T3CODE_RELAY_CLIENT_OTLP_TRACES_URL but buildTimeRelayClientTracing object ({tracesUrl, tracesDataset, tracesToken}) could not be extracted",
    );
  }
  if (!otlp.otlpReferencedInBundle && !otlp.found) {
    if (!otlp.otlpTracingKeysPresent) {
      warnings.push(
        "Neither T3CODE_RELAY_CLIENT_OTLP_TRACES_URL nor OTLP tracing keys ({tracesUrl, tracesDataset, tracesToken}) were found in server bundle; OTLP tracing config will be empty (verify upstream did not rename OTLP keys)",
      );
    } else {
      warnings.push(
        "OTLP tracing keys ({tracesUrl, tracesDataset, tracesToken}) were found without T3CODE_RELAY_CLIENT_OTLP_TRACES_URL and could not be extracted; OTLP tracing config will be empty",
      );
    }
  }
  const otlpNonEmptyCount = [otlp.otlpTracesUrl, otlp.otlpTracesDataset, otlp.otlpTracesToken].filter(
    Boolean,
  ).length;
  if (otlpNonEmptyCount > 0 && otlpNonEmptyCount < 3) {
    throw new Error(
      `Extracted partial OTLP relay tracing config (url=${Boolean(otlp.otlpTracesUrl)}, dataset=${Boolean(otlp.otlpTracesDataset)}, token=${Boolean(otlp.otlpTracesToken)})`,
    );
  }
  if (otlp.otlpTracesUrl && !validateHttpsUrl(otlp.otlpTracesUrl)) {
    throw new Error(`Extracted invalid OTLP traces URL: ${otlp.otlpTracesUrl}`);
  }

  // Desktop cross-checks (preload.cjs connectConfig + main.cjs Clerk key)
  let clerkJwtTemplate = "";
  let clerkJwtProvenance = { strategy: null, chunk: null, status: null };
  if (desktopPreloadTxt !== null) {
    const preload = extractDesktopPreloadConnectConfig(desktopPreloadTxt);
    if (preload.connectConfig) {
      if (preload.connectConfig.clerkPublishableKey !== clerkPublishableKey) {
        throw new Error(
          "Desktop preload.cjs connectConfig.clerkPublishableKey does not match server Clerk publishable key",
        );
      }
      if (preload.connectConfig.relayUrl !== relayUrl) {
        throw new Error(
          `Desktop preload.cjs connectConfig.relayUrl (${preload.connectConfig.relayUrl}) does not match server relayUrl (${relayUrl})`,
        );
      }
      clerkJwtTemplate = preload.connectConfig.clerkJwtTemplate;
      clerkJwtProvenance = {
        strategy: preload.strategy || "desktop-preload-connectConfig",
        chunk: "apps/desktop/dist-electron/preload.cjs",
        status: preload.status,
      };
    } else {
      clerkJwtProvenance = {
        strategy: null,
        chunk: "apps/desktop/dist-electron/preload.cjs",
        status: preload.status,
        ...(preload.reason ? { reason: preload.reason } : {}),
      };
      if (preload.status === "unextractable") {
        warnings.push(
          `Desktop preload.cjs defines a non-null connectConfig that could not be extracted (${preload.reason})`,
        );
      } else if (preload.status === "missing") {
        warnings.push("Could not locate connectConfig in apps/desktop/dist-electron/preload.cjs");
      }
    }
  }

  if (desktopMainTxt !== null) {
    const mainKey = extractDesktopMainClerkKey(desktopMainTxt);
    if (mainKey) {
      if (mainKey !== clerkPublishableKey) {
        throw new Error(
          "Desktop main.cjs Clerk publishable key does not match server Clerk publishable key",
        );
      }
    } else if (!desktopMainTxt.includes(clerkPublishableKey)) {
      throw new Error(
        "Official desktop main.cjs does not contain the server Clerk publishable key",
      );
    }
  }

  // Version & channels
  const appVersion = packageJson ? packageJson.buildVersion || packageJson.version || null : null;
  const commitHash = packageJson ? packageJson.t3codeCommitHash || null : null;
  const derived = deriveChannelsFromVersion(appVersion);
  const bundleChannels = extractChannelsFromChunks(chunks, resolver);

  if (
    derived.telemetryChannel &&
    bundleChannels.telemetryChannel &&
    bundleChannels.telemetryChannel.value !== derived.telemetryChannel
  ) {
    throw new Error(
      `Compiled telemetryChannel (${bundleChannels.telemetryChannel.value}) disagrees with appVersion (${appVersion} -> ${derived.telemetryChannel})`,
    );
  }
  if (
    derived.buildChannel &&
    bundleChannels.buildChannel &&
    bundleChannels.buildChannel.value !== derived.buildChannel
  ) {
    throw new Error(
      `Compiled buildChannel (${bundleChannels.buildChannel.value}) disagrees with appVersion (${appVersion} -> ${derived.buildChannel})`,
    );
  }

  const telemetryChannel = derived.telemetryChannel ?? bundleChannels.telemetryChannel?.value ?? null;
  const buildChannel = derived.buildChannel ?? bundleChannels.buildChannel?.value ?? null;

  return {
    appVersion,
    commitHash,
    buildChannel,
    telemetryChannel,
    relayUrl,
    clerkPublishableKey,
    clerkCliOAuthClientId,
    clerkJwtTemplate,
    otlpTracesUrl: otlp.otlpTracesUrl,
    otlpTracesDataset: otlp.otlpTracesDataset,
    otlpTracesToken: otlp.otlpTracesToken,
    serverChunkCount: chunks.length,
    provenance: {
      relayUrl: { strategy: relayPick.strategy, chunk: relayPick.chunk },
      clerkPublishableKey: { strategy: clerkKeyPick.strategy, chunk: clerkKeyPick.chunk },
      clerkCliOAuthClientId: { strategy: clerkClientPick.strategy, chunk: clerkClientPick.chunk },
      clerkJwtTemplate: clerkJwtProvenance,
      otlpTraces: {
        strategy: otlp.strategy,
        chunk: otlp.chunk,
        presentInBundle: otlp.otlpReferencedInBundle,
        configured: otlpNonEmptyCount === 3,
      },
      telemetryChannel: {
        strategy: bundleChannels.telemetryChannel?.strategy ?? (derived.telemetryChannel ? "version-derived" : null),
        chunk: bundleChannels.telemetryChannel?.chunk ?? null,
      },
      buildChannel: {
        strategy: bundleChannels.buildChannel?.strategy ?? (derived.buildChannel ? "version-derived" : null),
        chunk: bundleChannels.buildChannel?.chunk ?? null,
      },
    },
    warnings,
  };
}

export function collectServerBundlePathsFromHeader(header) {
  const distRoot = header?.files?.apps?.files?.server?.files?.dist;
  const distFiles = [];
  function walk(node, relPrefix) {
    if (!node?.files) return;
    for (const [name, child] of Object.entries(node.files)) {
      if (relPrefix === "apps/server/dist" && name === "client") continue;
      const relPath = `${relPrefix}/${name}`;
      if (child.files) {
        walk(child, relPath);
      } else if (SERVER_BUNDLE_FILE_RE.test(name)) {
        distFiles.push(relPath);
      }
    }
  }
  walk(distRoot, "apps/server/dist");
  distFiles.sort();
  return distFiles;
}

export function getServerEntrypointsFromHeader(header) {
  const distFilesObj = header?.files?.apps?.files?.server?.files?.dist?.files;
  if (!distFilesObj) return [];
  return Object.entries(distFilesObj)
    .filter(([name, node]) => !node.files && SERVER_BUNDLE_FILE_RE.test(name) && !HASHED_CHUNK_RE.test(name))
    .map(([name]) => name)
    .sort();
}

export async function extractBuildConfigFromAsar(
  asarPath,
  { extraAsarSearchDirs = [], worktreeDir = null, asarModule = null } = {},
) {
  const resolvedAsar = path.resolve(asarPath);
  const asar =
    asarModule ??
    (await loadAsar({
      ...(worktreeDir ? { worktreeDir } : {}),
      extraSearchDirs: extraAsarSearchDirs,
    }));

  const pkgJson = JSON.parse(asar.extractFile(resolvedAsar, "package.json").toString("utf8"));
  const appVersion = pkgJson.buildVersion || pkgJson.version;
  if (!appVersion) {
    throw new Error("Could not read version from official app.asar package.json");
  }

  const { header } = asar.getRawHeader(resolvedAsar);
  const distFiles = collectServerBundlePathsFromHeader(header);
  if (distFiles.length === 0) {
    throw new Error(`Official app.asar contains no server dist bundles under apps/server/dist`);
  }

  const chunks = distFiles.map((relPath) => ({
    relPath,
    text: asar.extractFile(resolvedAsar, relPath).toString("utf8"),
  }));

  const desktopFiles = header.files?.apps?.files?.desktop?.files?.["dist-electron"]?.files;
  const desktopMainTxt = desktopFiles?.["main.cjs"]
    ? asar.extractFile(resolvedAsar, "apps/desktop/dist-electron/main.cjs").toString("utf8")
    : null;
  const desktopPreloadTxt = desktopFiles?.["preload.cjs"]
    ? asar.extractFile(resolvedAsar, "apps/desktop/dist-electron/preload.cjs").toString("utf8")
    : null;

  const config = extractBuildConfigFromServerChunks(chunks, {
    desktopMainTxt,
    desktopPreloadTxt,
    packageJson: pkgJson,
  });

  return {
    ...config,
    serverEntrypoints: getServerEntrypointsFromHeader(header),
    hasDesktopMain: Boolean(desktopFiles?.["main.cjs"]),
    hasDesktopPreload: Boolean(desktopFiles?.["preload.cjs"]),
  };
}

export function collectServerBundleFilesFromDir(serverDistDir) {
  const rootDir = path.resolve(serverDistDir);
  if (!fs.existsSync(rootDir) || !fs.statSync(rootDir).isDirectory()) {
    throw new Error(`Server dist directory not found: ${rootDir}`);
  }
  const files = [];
  function walk(absDir, relPrefix) {
    const entries = fs
      .readdirSync(absDir, { withFileTypes: true })
      .sort((a, b) => a.name.localeCompare(b.name));
    for (const entry of entries) {
      if (relPrefix === "apps/server/dist" && entry.name === "client") continue;
      if (entry.name.endsWith(".map")) continue;
      const absPath = path.join(absDir, entry.name);
      const relPath = `${relPrefix}/${entry.name}`;
      if (entry.isDirectory()) {
        walk(absPath, relPath);
      } else if (entry.isFile() && SERVER_BUNDLE_FILE_RE.test(entry.name)) {
        files.push({ relPath, absPath });
      }
    }
  }
  walk(rootDir, "apps/server/dist");
  return files;
}

export function extractBuildConfigFromServerDist(serverDistDir) {
  const files = collectServerBundleFilesFromDir(serverDistDir);
  const chunks = files.map(({ relPath, absPath }) => ({
    relPath,
    text: fs.readFileSync(absPath, "utf8"),
  }));
  return extractBuildConfigFromServerChunks(chunks);
}

const STMT_START_KEYWORDS = new Set([
  "const",
  "let",
  "var",
  "export",
  "import",
  "function",
  "class",
  "return",
  "if",
  "for",
  "while",
  "switch",
  "try",
  "type",
  "interface",
]);

function tokenCanEndExpr(tok) {
  if (!tok) return false;
  if (
    tok.type === "string" ||
    tok.type === "template_no_sub" ||
    tok.type === "template_tail" ||
    tok.type === "number" ||
    tok.type === "regex" ||
    tok.type === "ident"
  ) {
    return true;
  }
  return tok.type === "punct" && (tok.value === "}" || tok.value === ")" || tok.value === "]" || tok.value === "++" || tok.value === "--");
}

function findMatchingCloser(tokens, openIdx, openChar, closeChar, limit = tokens.length) {
  let depth = 0;
  for (let i = openIdx; i < limit; i += 1) {
    const t = tokens[i];
    if (t.type === "punct") {
      if (t.value === openChar) depth += 1;
      else if (t.value === closeChar) {
        depth -= 1;
        if (depth === 0) return i;
      }
    }
  }
  return -1;
}

function findExprEnd(tokens, startIdx, { stopAtComma = false, limit = tokens.length } = {}) {
  let braceDepth = 0;
  let parenDepth = 0;
  let bracketDepth = 0;
  for (let i = startIdx; i < limit; i += 1) {
    const t = tokens[i];
    if (braceDepth === 0 && parenDepth === 0 && bracketDepth === 0) {
      if (t.type === "punct") {
        if (t.value === ";") return i;
        if (stopAtComma && t.value === ",") return i;
        if (t.value === "}" || t.value === ")" || t.value === "]") return i;
      } else if (
        i > startIdx &&
        t.type === "ident" &&
        STMT_START_KEYWORDS.has(t.value) &&
        tokenCanEndExpr(tokens[i - 1])
      ) {
        return i;
      }
    }
    if (t.type === "punct") {
      if (t.value === "{") braceDepth += 1;
      else if (t.value === "}" && braceDepth > 0) braceDepth -= 1;
      else if (t.value === "(") parenDepth += 1;
      else if (t.value === ")" && parenDepth > 0) parenDepth -= 1;
      else if (t.value === "[") bracketDepth += 1;
      else if (t.value === "]" && bracketDepth > 0) bracketDepth -= 1;
    }
  }
  return limit;
}

const MAX_STATIC_KEY_COMBINATIONS = 64;

function combineStaticKeyParts(partLists) {
  let acc = [""];
  for (const list of partLists) {
    if (list.length === 0) return null;
    const next = [];
    for (const prefix of acc) {
      for (const suffix of list) {
        next.push(prefix + suffix);
        if (next.length > MAX_STATIC_KEY_COMBINATIONS) return null;
      }
    }
    acc = next;
  }
  return acc;
}

function unwrapTsExpr(node) {
  let cur = node;
  while (cur) {
    if (
      tsApi.isParenthesizedExpression(cur) ||
      tsApi.isAsExpression(cur) ||
      tsApi.isSatisfiesExpression(cur) ||
      tsApi.isTypeAssertionExpression(cur) ||
      tsApi.isNonNullExpression(cur)
    ) {
      cur = cur.expression;
    } else {
      break;
    }
  }
  return cur;
}

function hasDeclareModifier(node) {
  if (!tsApi.canHaveModifiers(node)) return false;
  const mods = tsApi.getModifiers(node);
  return Boolean(mods && mods.some((m) => m.kind === tsApi.SyntaxKind.DeclareKeyword));
}

function hasRawDeclareModifier(node) {
  if (!node) return false;
  if (tsApi.canHaveModifiers(node)) {
    const mods = tsApi.getModifiers(node);
    if (mods && mods.some((m) => m.kind === tsApi.SyntaxKind.DeclareKeyword)) return true;
  }
  return Boolean(node.modifiers?.some((m) => m.kind === tsApi.SyntaxKind.DeclareKeyword));
}

function isInstantiatedModuleDeclaration(modNode) {
  if (!modNode || hasDeclareModifier(modNode) || !modNode.body) return false;
  if (tsApi.isModuleDeclaration(modNode.body)) {
    return isInstantiatedModuleDeclaration(modNode.body);
  }
  if (tsApi.isModuleBlock(modNode.body)) {
    for (const stmt of modNode.body.statements) {
      if (
        tsApi.isInterfaceDeclaration(stmt) ||
        tsApi.isTypeAliasDeclaration(stmt) ||
        tsApi.isEmptyStatement(stmt) ||
        hasDeclareModifier(stmt)
      ) {
        continue;
      }
      if (tsApi.isImportDeclaration(stmt)) {
        const ic = stmt.importClause;
        if (ic && ic.isTypeOnly) continue;
        if (
          ic &&
          !ic.name &&
          ic.namedBindings &&
          tsApi.isNamedImports(ic.namedBindings) &&
          ic.namedBindings.elements.length > 0 &&
          ic.namedBindings.elements.every((el) => el.isTypeOnly)
        ) {
          continue;
        }
        return true;
      }
      if (tsApi.isImportEqualsDeclaration(stmt)) {
        if (stmt.isTypeOnly) continue;
        return true;
      }
      if (tsApi.isExportDeclaration(stmt)) {
        if (stmt.isTypeOnly) continue;
        if (
          stmt.exportClause &&
          tsApi.isNamedExports(stmt.exportClause) &&
          stmt.exportClause.elements.length > 0 &&
          stmt.exportClause.elements.every((el) => el.isTypeOnly)
        ) {
          continue;
        }
        return true;
      }
      if (tsApi.isModuleDeclaration(stmt)) {
        if (
          isInstantiatedModuleDeclaration(stmt) ||
          (stmt.body && tsApi.isModuleDeclaration(stmt.body))
        ) {
          return true;
        }
        continue;
      }
      return true;
    }
    return false;
  }
  return false;
}

function isSkippableRuntimeNode(node) {
  if (!node) return true;
  if (tsApi.isExpressionWithTypeArguments(node)) return false;
  if (tsApi.isTypeNode(node)) return true;
  if (
    tsApi.isInterfaceDeclaration(node) ||
    tsApi.isTypeAliasDeclaration(node) ||
    tsApi.isTypeParameterDeclaration(node) ||
    tsApi.isPropertySignature(node) ||
    tsApi.isMethodSignature(node) ||
    tsApi.isCallSignatureDeclaration(node) ||
    tsApi.isConstructSignatureDeclaration(node) ||
    tsApi.isIndexSignatureDeclaration(node) ||
    tsApi.isImportDeclaration(node) ||
    tsApi.isImportEqualsDeclaration(node) ||
    tsApi.isExportDeclaration(node)
  ) {
    return true;
  }
  if (hasDeclareModifier(node)) {
    if (
      tsApi.isExportAssignment(node) ||
      tsApi.isParameter(node) ||
      (node.parent && tsApi.isObjectLiteralExpression(node.parent))
    ) {
      return false;
    }
    return true;
  }
  if (tsApi.isHeritageClause(node) && node.token === tsApi.SyntaxKind.ImplementsKeyword) {
    return true;
  }
  return false;
}

function forEachRuntimeChild(node, callback) {
  if (tsApi.isExpressionWithTypeArguments(node)) {
    if (node.expression) callback(node.expression);
    return;
  }
  if (tsApi.isHeritageClause(node)) {
    if (node.token === tsApi.SyntaxKind.ExtendsKeyword && node.types) {
      for (const typeNode of node.types) {
        if (typeNode.expression) callback(typeNode.expression);
      }
    }
    return;
  }
  tsApi.forEachChild(node, (child) => {
    if (!isSkippableRuntimeNode(child)) {
      callback(child);
    }
  });
}

function forEachScopeChild(node, callback) {
  if (tsApi.isExpressionWithTypeArguments(node)) {
    if (node.expression) callback(node.expression);
    return;
  }
  if (tsApi.isHeritageClause(node)) {
    if (node.token === tsApi.SyntaxKind.ExtendsKeyword && node.types) {
      for (const typeNode of node.types) {
        if (typeNode.expression) callback(typeNode.expression);
      }
    }
    return;
  }
  tsApi.forEachChild(node, (child) => {
    if (
      tsApi.isImportDeclaration(child) ||
      tsApi.isImportEqualsDeclaration(child) ||
      tsApi.isExportDeclaration(child) ||
      !isSkippableRuntimeNode(child)
    ) {
      callback(child);
    }
  });
}

function isFunctionLikeNode(node) {
  return (
    tsApi.isFunctionDeclaration(node) ||
    tsApi.isFunctionExpression(node) ||
    tsApi.isArrowFunction(node) ||
    tsApi.isMethodDeclaration(node) ||
    tsApi.isGetAccessorDeclaration(node) ||
    tsApi.isSetAccessorDeclaration(node) ||
    tsApi.isConstructorDeclaration(node)
  );
}

function isFunctionOrClassBoundary(node) {
  return (
    isFunctionLikeNode(node) ||
    tsApi.isClassDeclaration(node) ||
    tsApi.isClassExpression(node) ||
    tsApi.isClassStaticBlockDeclaration(node)
  );
}

function forEachOuterThisChild(node, root, callback) {
  if (!node || isSkippableRuntimeNode(node)) return;
  if (node !== root && node !== root.body) {
    if (
      tsApi.isFunctionDeclaration(node) ||
      tsApi.isFunctionExpression(node) ||
      tsApi.isConstructorDeclaration(node) ||
      tsApi.isClassStaticBlockDeclaration(node)
    ) {
      return;
    }
    if (
      tsApi.isMethodDeclaration(node) ||
      tsApi.isGetAccessorDeclaration(node) ||
      tsApi.isSetAccessorDeclaration(node)
    ) {
      if (node.name && tsApi.isComputedPropertyName(node.name) && node.name.expression) {
        callback(node.name.expression);
      }
      return;
    }
    if (tsApi.isClassDeclaration(node) || tsApi.isClassExpression(node)) {
      if (node.heritageClauses) {
        for (const hc of node.heritageClauses) {
          if (hc.token === tsApi.SyntaxKind.ExtendsKeyword && hc.types) {
            for (const typeNode of hc.types) {
              if (typeNode.expression && !isSkippableRuntimeNode(typeNode.expression)) {
                callback(typeNode.expression);
              }
            }
          }
        }
      }
      if (node.members) {
        for (const member of node.members) {
          if (member.name && tsApi.isComputedPropertyName(member.name) && member.name.expression) {
            callback(member.name.expression);
          }
        }
      }
      return;
    }
  }
  forEachRuntimeChild(node, callback);
}

function formatAstSlice(node, sf, maxLen = 80) {
  const text = node.getText(sf).replace(/\s+/g, " ").trim();
  return text.length > maxLen ? `${text.slice(0, maxLen - 3)}...` : text;
}

function createLexicalScope(parent = null, isFunctionScope = false) {
  return {
    parent,
    isFunctionScope,
    bindings: new Map(),
  };
}

function isSupportedWriteAssignOp(kind) {
  return (
    kind === tsApi.SyntaxKind.EqualsToken ||
    kind === tsApi.SyntaxKind.QuestionQuestionEqualsToken ||
    kind === tsApi.SyntaxKind.BarBarEqualsToken ||
    kind === tsApi.SyntaxKind.AmpersandAmpersandEqualsToken
  );
}

function isAnyCompoundAssignOp(kind) {
  return (
    kind >= tsApi.SyntaxKind.FirstCompoundAssignment &&
    kind <= tsApi.SyntaxKind.LastCompoundAssignment
  );
}

function hasExportModifier(node) {
  if (!node || !tsApi.canHaveModifiers(node)) return false;
  const mods = tsApi.getModifiers(node);
  return Boolean(mods && mods.some((m) => m.kind === tsApi.SyntaxKind.ExportKeyword));
}

function hasParamPropertyModifier(node) {
  if (!node || !tsApi.canHaveModifiers(node)) return false;
  const mods = tsApi.getModifiers(node);
  return Boolean(
    mods &&
      mods.some(
        (m) =>
          m.kind === tsApi.SyntaxKind.PublicKeyword ||
          m.kind === tsApi.SyntaxKind.PrivateKeyword ||
          m.kind === tsApi.SyntaxKind.ProtectedKeyword ||
          m.kind === tsApi.SyntaxKind.ReadonlyKeyword ||
          m.kind === tsApi.SyntaxKind.OverrideKeyword,
      ),
  );
}

function hasStaticModifier(node) {
  if (!node || !tsApi.canHaveModifiers(node)) return false;
  const mods = tsApi.getModifiers(node);
  return Boolean(mods && mods.some((m) => m.kind === tsApi.SyntaxKind.StaticKeyword));
}

function isDynamicImportCall(node) {
  if (!node || !tsApi.isCallExpression(node)) return false;
  const callee = unwrapTsExpr(node.expression);
  if (!callee) return false;
  if (callee.kind === tsApi.SyntaxKind.ImportKeyword) return true;
  if (tsApi.isMetaProperty(callee) && callee.keywordToken === tsApi.SyntaxKind.ImportKeyword) {
    return true;
  }
  if (tsApi.isPropertyAccessExpression(callee)) {
    const base = unwrapTsExpr(callee.expression);
    return Boolean(base && base.kind === tsApi.SyntaxKind.ImportKeyword);
  }
  return false;
}

function patternHasIdentName(nameNode, targetName) {
  if (!nameNode) return false;
  if (tsApi.isIdentifier(nameNode)) return nameNode.text === targetName;
  if (tsApi.isObjectBindingPattern(nameNode) || tsApi.isArrayBindingPattern(nameNode)) {
    return nameNode.elements.some(
      (el) => tsApi.isBindingElement(el) && patternHasIdentName(el.name, targetName),
    );
  }
  return false;
}

function unwrapCommaAndTsExpr(node) {
  let cur = unwrapTsExpr(node);
  while (
    cur &&
    tsApi.isBinaryExpression(cur) &&
    cur.operatorToken.kind === tsApi.SyntaxKind.CommaToken
  ) {
    cur = unwrapTsExpr(cur.right);
  }
  return cur;
}

function isDiscardedExprResult(exprNode) {
  let cur = exprNode;
  while (cur && cur.parent) {
    const p = cur.parent;
    if (
      tsApi.isParenthesizedExpression(p) ||
      tsApi.isAsExpression(p) ||
      tsApi.isSatisfiesExpression(p) ||
      tsApi.isTypeAssertionExpression(p) ||
      tsApi.isNonNullExpression(p)
    ) {
      cur = p;
      continue;
    }
    if (tsApi.isExpressionStatement(p) || tsApi.isVoidExpression(p)) {
      return true;
    }
    if (tsApi.isForStatement(p) && (p.initializer === cur || p.incrementor === cur)) {
      return true;
    }
    if (
      tsApi.isBinaryExpression(p) &&
      p.operatorToken.kind === tsApi.SyntaxKind.CommaToken &&
      p.left === cur
    ) {
      return true;
    }
    return false;
  }
  return false;
}

function isNumericIndexExpr(expr) {
  const e = unwrapTsExpr(expr);
  if (!e) return false;
  if (tsApi.isNumericLiteral(e)) return true;
  if (
    tsApi.isPrefixUnaryExpression(e) &&
    (e.operator === tsApi.SyntaxKind.PlusToken || e.operator === tsApi.SyntaxKind.MinusToken)
  ) {
    const inner = unwrapTsExpr(e.operand);
    return Boolean(inner && tsApi.isNumericLiteral(inner));
  }
  return false;
}

function exprUnwrapsToObjectLiteral(expr) {
  let cur = unwrapTsExpr(expr);
  while (cur && tsApi.isBinaryExpression(cur)) {
    const op = cur.operatorToken.kind;
    if (
      op === tsApi.SyntaxKind.EqualsToken ||
      op === tsApi.SyntaxKind.QuestionQuestionEqualsToken ||
      op === tsApi.SyntaxKind.BarBarEqualsToken ||
      op === tsApi.SyntaxKind.AmpersandAmpersandEqualsToken ||
      op === tsApi.SyntaxKind.CommaToken
    ) {
      cur = unwrapTsExpr(cur.right);
      continue;
    }
    break;
  }
  return Boolean(cur && tsApi.isObjectLiteralExpression(cur));
}

function auditDefineAccessorThisUsage(fnNode, ctx, unresolved) {
  if (!fnNode || !fnNode.body || !unresolved) return;
  let foundThis = false;
  function walk(node) {
    if (!node || foundThis || isSkippableRuntimeNode(node)) return;
    if (node.kind === tsApi.SyntaxKind.ThisKeyword || node.kind === tsApi.SyntaxKind.SuperKeyword) {
      foundThis = true;
      return;
    }
    // Arrow functions inherit lexical `this`; regular functions, classes, and accessors rebind `this`,
    // while computed member names and class `extends` clauses still evaluate with the outer `this`.
    forEachOuterThisChild(node, fnNode, walk);
  }
  for (const param of fnNode.parameters ?? []) {
    walk(param);
  }
  walk(fnNode.body);
  if (foundThis) {
    unresolved.push(
      `unresolved "this"/"super" access inside define accessor/method "${formatAstSlice(fnNode, ctx.sf)}"`,
    );
  }
}

function auditCallableExprThisUsage(expr, scope, ctx, unresolved, visited = new Set()) {
  if (!unresolved) return;
  const e = unwrapCommaAndTsExpr(expr);
  if (!e) {
    unresolved.push('unresolved getter/accessor function expression may mutate "this"');
    return;
  }
  if (e.kind === tsApi.SyntaxKind.NullKeyword || tsApi.isVoidExpression(e)) {
    return;
  }
  if (tsApi.isFunctionExpression(e) || tsApi.isArrowFunction(e)) {
    auditDefineAccessorThisUsage(e, ctx, unresolved);
    return;
  }
  if (tsApi.isConditionalExpression(e)) {
    auditCallableExprThisUsage(e.whenTrue, scope, ctx, unresolved, visited);
    auditCallableExprThisUsage(e.whenFalse, scope, ctx, unresolved, visited);
    return;
  }
  if (tsApi.isBinaryExpression(e)) {
    const op = e.operatorToken.kind;
    if (
      op === tsApi.SyntaxKind.BarBarToken ||
      op === tsApi.SyntaxKind.QuestionQuestionToken ||
      op === tsApi.SyntaxKind.QuestionQuestionEqualsToken ||
      op === tsApi.SyntaxKind.BarBarEqualsToken ||
      op === tsApi.SyntaxKind.AmpersandAmpersandEqualsToken
    ) {
      auditCallableExprThisUsage(e.left, scope, ctx, unresolved, visited);
      auditCallableExprThisUsage(e.right, scope, ctx, unresolved, visited);
      return;
    }
    if (
      op === tsApi.SyntaxKind.AmpersandAmpersandToken ||
      op === tsApi.SyntaxKind.CommaToken ||
      op === tsApi.SyntaxKind.EqualsToken
    ) {
      auditCallableExprThisUsage(e.right, scope, ctx, unresolved, visited);
      return;
    }
  }
  if (tsApi.isIdentifier(e)) {
    if (e.text === "undefined" && !ctx.lookupSlot(scope, "undefined")) return;
    const slot = ctx.lookupSlot(scope, e.text);
    if (!slot || slot.hasUnknownWrite || (slot.fnDecls.length === 0 && slot.values.length === 0)) {
      unresolved.push(`unresolved getter/accessor function "${e.text}" may mutate "this"`);
      return;
    }
    if (visited.has(slot.id)) return;
    const nextVisited = new Set(visited);
    nextVisited.add(slot.id);
    for (const fnDecl of slot.fnDecls) {
      auditDefineAccessorThisUsage(fnDecl.node, ctx, unresolved);
    }
    for (const val of slot.values) {
      auditCallableExprThisUsage(val.expr, val.scope, ctx, unresolved, nextVisited);
    }
    return;
  }
  unresolved.push(
    `unresolved getter/accessor function "${formatAstSlice(e, ctx.sf)}" may mutate "this"`,
  );
}

function auditFunctionReturnedCallablesThisUsage(fnNode, scope, ctx, unresolved, visited = new Set()) {
  if (!fnNode || !fnNode.body || !unresolved) return;
  const body = fnNode.body;
  if (!tsApi.isBlock(body)) {
    auditCallableExprThisUsage(body, scope, ctx, unresolved, visited);
    return;
  }
  let foundReturn = false;
  function walkBody(node, currentScope) {
    if (!node || isSkippableRuntimeNode(node)) return;
    if (node !== body && isFunctionOrClassBoundary(node)) return;
    const activeScope = ctx.nodeToScope.get(node) ?? currentScope;
    if (tsApi.isReturnStatement(node)) {
      if (node.expression) {
        foundReturn = true;
        auditCallableExprThisUsage(node.expression, activeScope, ctx, unresolved, visited);
      }
      return;
    }
    forEachRuntimeChild(node, (child) => walkBody(child, activeScope));
  }
  walkBody(body, scope);
  if (!foundReturn) {
    unresolved.push(
      `unresolved getter returning accessor function "${formatAstSlice(fnNode, ctx.sf)}" may mutate "this"`,
    );
  }
}

function auditReturnedCoercionFromCallableExpr(expr, scope, ctx, unresolved, visited = new Set()) {
  if (!expr || !unresolved) return;
  const e = unwrapCommaAndTsExpr(expr);
  if (!e) return;
  if (tsApi.isArrowFunction(e) || tsApi.isFunctionExpression(e)) {
    const ownerScope = ctx.nodeToScope.get(e) ?? scope;
    const bodyScope =
      e.body && tsApi.isBlock(e.body) ? ctx.nodeToScope.get(e.body) ?? ownerScope : ownerScope;
    auditFunctionReturnedCallablesThisUsage(e, bodyScope, ctx, unresolved, visited);
    return;
  }
  if (tsApi.isConditionalExpression(e)) {
    auditReturnedCoercionFromCallableExpr(e.whenTrue, scope, ctx, unresolved, visited);
    auditReturnedCoercionFromCallableExpr(e.whenFalse, scope, ctx, unresolved, visited);
    return;
  }
  if (tsApi.isBinaryExpression(e)) {
    const op = e.operatorToken.kind;
    if (
      op === tsApi.SyntaxKind.BarBarToken ||
      op === tsApi.SyntaxKind.QuestionQuestionToken ||
      op === tsApi.SyntaxKind.QuestionQuestionEqualsToken ||
      op === tsApi.SyntaxKind.BarBarEqualsToken ||
      op === tsApi.SyntaxKind.AmpersandAmpersandEqualsToken
    ) {
      auditReturnedCoercionFromCallableExpr(e.left, scope, ctx, unresolved, visited);
      auditReturnedCoercionFromCallableExpr(e.right, scope, ctx, unresolved, visited);
      return;
    }
    if (op === tsApi.SyntaxKind.AmpersandAmpersandToken || op === tsApi.SyntaxKind.EqualsToken) {
      auditReturnedCoercionFromCallableExpr(e.right, scope, ctx, unresolved, visited);
      return;
    }
  }
  if (tsApi.isIdentifier(e)) {
    const slot = ctx.lookupSlot(scope, e.text);
    if (
      !slot ||
      slot.hasUnknownWrite ||
      (slot.values.length === 0 && slot.fnDecls.length === 0)
    ) {
      unresolved.push(
        `unresolved coercion descriptor getter "${e.text}" may return a "this"-mutating callback`,
      );
      return;
    }
    if (visited.has(slot.id)) return;
    const nextVisited = new Set(visited);
    nextVisited.add(slot.id);
    for (const val of slot.values) {
      auditReturnedCoercionFromCallableExpr(val.expr, val.scope, ctx, unresolved, nextVisited);
    }
    for (const fnDecl of slot.fnDecls) {
      auditFunctionReturnedCallablesThisUsage(
        fnDecl.node,
        fnDecl.bodyScope,
        ctx,
        unresolved,
        nextVisited,
      );
    }
    return;
  }
  unresolved.push(
    `unresolved coercion descriptor getter "${formatAstSlice(e, ctx.sf)}" may return a "this"-mutating callback`,
  );
}

function isNullOrUndefinedLiteralExpr(expr, scope, ctx) {
  const e = unwrapCommaAndTsExpr(expr);
  if (!e) return false;
  if (e.kind === tsApi.SyntaxKind.NullKeyword) return true;
  if (tsApi.isIdentifier(e) && e.text === "undefined" && !ctx.lookupSlot(scope, "undefined")) {
    return true;
  }
  return false;
}

function auditDefineDescriptorThisUsage(expr, scope, ctx, unresolved, visited = new Set()) {
  if (!expr || !unresolved) return;
  const d = unwrapCommaAndTsExpr(expr);
  if (!d) return;
  if (tsApi.isConditionalExpression(d)) {
    auditDefineDescriptorThisUsage(d.whenTrue, scope, ctx, unresolved, visited);
    auditDefineDescriptorThisUsage(d.whenFalse, scope, ctx, unresolved, visited);
    return;
  }
  if (tsApi.isBinaryExpression(d)) {
    const op = d.operatorToken.kind;
    if (
      op === tsApi.SyntaxKind.BarBarToken ||
      op === tsApi.SyntaxKind.QuestionQuestionToken ||
      op === tsApi.SyntaxKind.QuestionQuestionEqualsToken ||
      op === tsApi.SyntaxKind.BarBarEqualsToken ||
      op === tsApi.SyntaxKind.AmpersandAmpersandEqualsToken
    ) {
      auditDefineDescriptorThisUsage(d.left, scope, ctx, unresolved, visited);
      auditDefineDescriptorThisUsage(d.right, scope, ctx, unresolved, visited);
      return;
    }
    if (op === tsApi.SyntaxKind.AmpersandAmpersandToken || op === tsApi.SyntaxKind.EqualsToken) {
      auditDefineDescriptorThisUsage(d.right, scope, ctx, unresolved, visited);
      return;
    }
  }
  if (tsApi.isIdentifier(d)) {
    const slot = ctx.lookupSlot(scope, d.text);
    if (
      !slot ||
      slot.hasUnknownWrite ||
      (slot.values.length === 0 && slot.propWrites.length === 0 && slot.assignCalls.length === 0)
    ) {
      unresolved.push(`unresolved define descriptor "${d.text}" may mutate "this"`);
      return;
    }
    if (visited.has(slot.id)) return;
    const nextVisited = new Set(visited);
    nextVisited.add(slot.id);
    for (const val of slot.values) {
      auditDefineDescriptorThisUsage(val.expr, val.scope, ctx, unresolved, nextVisited);
    }
    for (const pw of slot.propWrites) {
      if (pw.kind === "unknown") {
        unresolved.push(pw.reason || `unresolved descriptor write on "${d.text}"`);
      } else if (pw.kind === "assign" || pw.kind === "prop") {
        const keyRes =
          typeof pw.keyText === "string"
            ? { keys: [pw.keyText], complete: true }
            : pw.keyExpr
              ? resolveStaticStringKeysAst(pw.keyExpr, pw.scope, ctx)
              : { keys: [], complete: false };
        if (
          !keyRes.complete ||
          keyRes.keys.length === 0 ||
          keyRes.keys.includes("get") ||
          keyRes.keys.includes("set")
        ) {
          auditCallableExprThisUsage(pw.valueExpr, pw.scope, ctx, unresolved, nextVisited);
        }
      } else {
        unresolved.push(`unresolved meta mutation on descriptor "${d.text}"`);
      }
    }
    for (const ac of slot.assignCalls) {
      if (ac.isDefineProperties) {
        unresolved.push(`unresolved defineProperties on descriptor "${d.text}"`);
      } else {
        for (const src of ac.sources) {
          auditDefineDescriptorThisUsage(src, ac.scope, ctx, unresolved, nextVisited);
        }
      }
    }
    return;
  }
  if (tsApi.isObjectLiteralExpression(d)) {
    for (const prop of d.properties) {
      if (tsApi.isSpreadAssignment(prop)) {
        auditDefineDescriptorThisUsage(prop.expression, scope, ctx, unresolved, visited);
        continue;
      }
      if (tsApi.isShorthandPropertyAssignment(prop)) {
        if (prop.name.text === "get" || prop.name.text === "set") {
          auditCallableExprThisUsage(prop.name, scope, ctx, unresolved, visited);
        }
        continue;
      }
      if (
        tsApi.isGetAccessorDeclaration(prop) ||
        tsApi.isSetAccessorDeclaration(prop) ||
        tsApi.isMethodDeclaration(prop)
      ) {
        auditDefineAccessorThisUsage(prop, ctx, unresolved);
        if (tsApi.isGetAccessorDeclaration(prop)) {
          const info = resolvePropertyNameInfoAst(prop.name, scope, ctx);
          if (
            !info.complete ||
            info.keys.length === 0 ||
            info.keys.includes("get") ||
            info.keys.includes("set")
          ) {
            const ownerScope = ctx.nodeToScope.get(prop) ?? scope;
            const bodyScope =
              prop.body && tsApi.isBlock(prop.body)
                ? ctx.nodeToScope.get(prop.body) ?? ownerScope
                : ownerScope;
            auditFunctionReturnedCallablesThisUsage(prop, bodyScope, ctx, unresolved, visited);
          }
        }
        continue;
      }
      if (tsApi.isPropertyAssignment(prop)) {
        const info = resolvePropertyNameInfoAst(prop.name, scope, ctx);
        if (
          !info.complete ||
          info.keys.length === 0 ||
          info.keys.includes("get") ||
          info.keys.includes("set")
        ) {
          auditCallableExprThisUsage(prop.initializer, scope, ctx, unresolved, visited);
        } else {
          const init = unwrapTsExpr(prop.initializer);
          if (init && tsApi.isFunctionExpression(init)) {
            auditDefineAccessorThisUsage(init, ctx, unresolved);
          }
        }
      }
    }
    return;
  }
  unresolved.push(`unresolved define descriptor "${formatAstSlice(d, ctx.sf)}" may mutate "this"`);
}

function buildViteAstContext(sf) {
  const rootScope = createLexicalScope(null, true);
  const nodeToScope = new WeakMap();
  const allSlots = [];
  const defineNamedVars = [];
  const defineNamedSlotSet = new Set();
  const destructuredDefineSlots = new Set();
  const paramPropDefineSlots = new Set();
  const resolvedDefineSlots = new Set();
  const directDefineWrites = [];
  const auditedDefineValueNodes = new Set();
  const localExportDecls = [];
  const localDefaultExportSpecs = [];
  const newExpressions = [];
  const classNodes = [];
  const superDefinePassthroughArgs = new Set();
  const pendingDestructuredEls = [];
  const pendingTargetUnmodeledChecks = [];
  const pendingElementWriteChecks = [];
  const pendingTargetBracketChecks = [];
  const pendingMetaKeyChecks = [];
  const pendingAssignDestructChecks = [];
  const pendingJsonParseChecks = [];
  const pendingFromEntriesChecks = [];
  let hasUnsafeProcessImport = false;
  let hasUnsafeProcessWrite = false;

  function pushUndeclaredGlobalWrite(name, scope, node, reason) {
    if (name === "process") hasUnsafeProcessWrite = true;
    directDefineWrites.push({
      kind: "unknown",
      reason: reason ?? `unresolved write to undeclared global "${name}"`,
      scope,
      node,
    });
  }

  function getOrCreateSlot(scope, name) {
    let slot = scope.bindings.get(name);
    if (!slot) {
      slot = {
        id: {},
        name,
        values: [],
        fnDecls: [],
        classDecls: [],
        destructuredBindings: [],
        hasUnknownWrite: false,
        hasUnknownOriginWrite: false,
        hasNonDestructuredDefineUnknownWrite: false,
        hasUninitializedOrHoistedDecl: false,
        hadBuiltinOrigin: false,
        isParam: false,
        isDestructured: false,
        declFnOwner: undefined,
        isExportedDecl: false,
        propWrites: [],
        assignCalls: [],
      };
      scope.bindings.set(name, slot);
      allSlots.push(slot);
    }
    return slot;
  }

  function trackDefineNamedSlot(slot) {
    if (slot && /define/i.test(slot.name) && !defineNamedSlotSet.has(slot)) {
      defineNamedSlotSet.add(slot);
      defineNamedVars.push(slot);
    }
  }

  function lookupSlot(scope, name) {
    for (let cur = scope; cur; cur = cur.parent) {
      if (cur.bindings.has(name)) {
        return cur.bindings.get(name);
      }
    }
    return rootScope.bindings.get(name) ?? null;
  }

  function recordBindingPattern(
    nameNode,
    targetScope,
    evalScope,
    baseExpr,
    pathNodes,
    isExported,
    fnOwner,
    { isParam = false, forceUnknownOrigin = false, isVarDecl = false, isBlockScoped = true } = {},
  ) {
    if (!nameNode) return;
    if (tsApi.isIdentifier(nameNode)) {
      const name = nameNode.text;
      if (
        isVarDecl &&
        !isBlockScoped &&
        targetScope === rootScope &&
        SENSITIVE_GLOBAL_NAMES.has(name)
      ) {
        pushUndeclaredGlobalWrite(
          name,
          evalScope,
          nameNode,
          `unresolved top-level var "${name}" may alias global`,
        );
        return;
      }
      const slot =
        isVarDecl &&
        !isBlockScoped &&
        targetScope.paramScope &&
        targetScope.paramScope.bindings.has(name)
          ? targetScope.paramScope.bindings.get(name)
          : getOrCreateSlot(targetScope, name);
      slot.hasUnknownWrite = true;
      if (slot.declFnOwner === undefined) slot.declFnOwner = fnOwner;
      if (isExported) slot.isExportedDecl = true;
      if (isParam) {
        slot.isParam = true;
        slot.hasUnknownOriginWrite = true;
      } else if (forceUnknownOrigin) {
        slot.hasUnknownOriginWrite = true;
      }
      if (baseExpr && pathNodes && pathNodes.length > 0) {
        slot.isDestructured = true;
        slot.destructuredBindings.push({ baseExpr, pathNodes, scope: evalScope, isVarDecl });
      }
      return;
    }
    if (tsApi.isObjectBindingPattern(nameNode)) {
      for (const el of nameNode.elements) {
        if (!tsApi.isBindingElement(el)) continue;
        if (el.dotDotDotToken) {
          recordBindingPattern(el.name, targetScope, evalScope, null, null, isExported, fnOwner, {
            isParam,
            forceUnknownOrigin: true,
            isVarDecl,
            isBlockScoped,
          });
          continue;
        }
        const propNameNode = el.propertyName ?? (tsApi.isIdentifier(el.name) ? el.name : null);
        if (propNameNode) {
          pendingDestructuredEls.push({
            propNameNode,
            boundNameNode: el.name,
            defaultExpr: el.initializer ?? null,
            evalScope,
            targetScope,
            node: el,
          });
        }
        const nextPath = baseExpr && pathNodes && propNameNode ? [...pathNodes, propNameNode] : null;
        recordBindingPattern(
          el.name,
          targetScope,
          evalScope,
          baseExpr,
          nextPath,
          isExported,
          fnOwner,
          {
            isParam,
            forceUnknownOrigin: forceUnknownOrigin || !baseExpr || Boolean(el.initializer),
            isVarDecl,
            isBlockScoped,
          },
        );
      }
      return;
    }
    if (tsApi.isArrayBindingPattern(nameNode)) {
      for (const el of nameNode.elements) {
        if (tsApi.isBindingElement(el)) {
          recordBindingPattern(el.name, targetScope, evalScope, null, null, isExported, fnOwner, {
            isParam,
            forceUnknownOrigin: true,
            isVarDecl,
            isBlockScoped,
          });
        }
      }
    }
  }

  function recordImportBindings(importNode) {
    const ic = importNode.importClause;
    if (!ic || ic.isTypeOnly) return;
    const importSource =
      importNode.moduleSpecifier && tsApi.isStringLiteral(importNode.moduleSpecifier)
        ? importNode.moduleSpecifier.text
        : null;
    if (ic.name && tsApi.isIdentifier(ic.name)) {
      const slot = getOrCreateSlot(rootScope, ic.name.text);
      slot.hasUnknownWrite = true;
      slot.hasUnknownOriginWrite = true;
      slot.isImported = true;
      slot.importSource = importSource;
      slot.importedName = "default";
    }
    const nb = ic.namedBindings;
    if (!nb) return;
    if (tsApi.isNamespaceImport(nb)) {
      const slot = getOrCreateSlot(rootScope, nb.name.text);
      slot.hasUnknownWrite = true;
      slot.hasUnknownOriginWrite = true;
      slot.isImported = true;
      slot.importSource = importSource;
      slot.importedName = "*";
    } else if (tsApi.isNamedImports(nb)) {
      for (const el of nb.elements) {
        if (el.isTypeOnly) continue;
        if (el.name && tsApi.isIdentifier(el.name)) {
          const slot = getOrCreateSlot(rootScope, el.name.text);
          slot.hasUnknownWrite = true;
          slot.hasUnknownOriginWrite = true;
          slot.isImported = true;
          slot.importSource = importSource;
          slot.importedName = (el.propertyName ?? el.name).text;
        }
      }
    }
  }

  function recordVarDecl(decl, declScope, fnScope, isBlockScoped, fnOwner, isExported) {
    const targetScope = isBlockScoped ? declScope : fnScope;
    if (tsApi.isIdentifier(decl.name)) {
      const name = decl.name.text;
      if (targetScope === rootScope && !isBlockScoped && SENSITIVE_GLOBAL_NAMES.has(name)) {
        pushUndeclaredGlobalWrite(
          name,
          declScope,
          decl,
          `unresolved top-level var "${name}" may alias global`,
        );
        return;
      }
      const slot =
        !isBlockScoped && targetScope.paramScope && targetScope.paramScope.bindings.has(name)
          ? targetScope.paramScope.bindings.get(name)
          : getOrCreateSlot(targetScope, name);
      if (!isBlockScoped) {
        for (let cur = declScope; cur && cur !== fnScope; cur = cur.parent) {
          if (cur.isCatchScope && cur.bindings.has(name)) {
            slot.hasUnknownWrite = true;
            slot.hasUnknownOriginWrite = true;
            break;
          }
        }
      }
      if (slot.declFnOwner === undefined) slot.declFnOwner = fnOwner;
      if (isExported) slot.isExportedDecl = true;
      if (!decl.initializer || !isBlockScoped) {
        slot.hasUninitializedOrHoistedDecl = true;
      }
      if (decl.initializer) {
        slot.values.push({ expr: decl.initializer, scope: declScope, node: decl });
      }
      trackDefineNamedSlot(slot);
    } else {
      recordBindingPattern(
        decl.name,
        targetScope,
        declScope,
        decl.initializer ?? null,
        [],
        isExported,
        fnOwner,
        { isVarDecl: true, isBlockScoped },
      );
    }
  }

  function walkScopePass(node, currentScope, currentFnScope, currentFnNode, inExportedStmt) {
    if (!node) return;
    if (tsApi.isImportDeclaration(node)) {
      if (hasDeclareModifier(node)) {
        if (!(node.importClause && node.importClause.isTypeOnly)) {
          directDefineWrites.push({
            kind: "unknown",
            reason: `unresolved declare import declaration "${formatAstSlice(node, sf)}"`,
            scope: currentScope,
            node,
          });
        }
        return;
      }
      if (!(node.importClause && node.importClause.isTypeOnly)) {
        if (!node.moduleSpecifier || !tsApi.isStringLiteral(node.moduleSpecifier)) {
          hasUnsafeProcessImport = true;
          directDefineWrites.push({
            kind: "unknown",
            reason: `unresolved unsafe builtin or URL import "${formatAstSlice(node.moduleSpecifier ?? node, sf)}"`,
            scope: currentScope,
            node,
          });
        } else {
          const rawSpec = node.moduleSpecifier.text;
          const normalizedForScheme = rawSpec.replace(/[\u0000-\u001f\u007f]+/g, "").trim();
          if (
            isUnsafeProcessImportSpecifier(rawSpec) ||
            DATA_URL_IMPORT_RE.test(normalizedForScheme)
          ) {
            hasUnsafeProcessImport = true;
            directDefineWrites.push({
              kind: "unknown",
              reason: `unresolved unsafe builtin or URL import "${formatAstSlice(node.moduleSpecifier, sf)}"`,
              scope: currentScope,
              node,
            });
          }
        }
      }
      recordImportBindings(node);
      return;
    }
    if (tsApi.isImportEqualsDeclaration(node)) {
      if (hasDeclareModifier(node)) {
        if (!node.isTypeOnly) {
          directDefineWrites.push({
            kind: "unknown",
            reason: `unresolved declare import-equals declaration "${formatAstSlice(node, sf)}"`,
            scope: currentScope,
            node,
          });
        }
        return;
      }
      if (!node.isTypeOnly) {
        if (
          node.moduleReference &&
          tsApi.isExternalModuleReference(node.moduleReference) &&
          (!node.moduleReference.expression ||
            !tsApi.isStringLiteral(node.moduleReference.expression) ||
            isUnsafeProcessImportSpecifier(node.moduleReference.expression.text))
        ) {
          hasUnsafeProcessImport = true;
        }
        if (node.name && tsApi.isIdentifier(node.name)) {
          if (SENSITIVE_GLOBAL_NAMES.has(node.name.text)) {
            if (node.name.text === "process") hasUnsafeProcessWrite = true;
          } else {
            const slot = getOrCreateSlot(currentScope, node.name.text);
            slot.hasUnknownWrite = true;
            slot.hasUnknownOriginWrite = true;
          }
        }
        directDefineWrites.push({
          kind: "unknown",
          reason: `unresolved runtime import-equals alias "${formatAstSlice(node, sf)}"`,
          scope: currentScope,
          node,
        });
      }
      return;
    }
    if (tsApi.isExportDeclaration(node)) {
      if (hasDeclareModifier(node)) {
        if (!node.isTypeOnly) {
          directDefineWrites.push({
            kind: "unknown",
            reason: `unresolved declare export declaration "${formatAstSlice(node, sf)}"`,
            scope: currentScope,
            node,
          });
        }
        return;
      }
      if (!node.isTypeOnly) {
        if (node.exportClause && tsApi.isNamedExports(node.exportClause)) {
          for (const spec of node.exportClause.elements) {
            if (
              !spec.isTypeOnly &&
              spec.name &&
              (tsApi.isIdentifier(spec.name) || tsApi.isStringLiteral(spec.name))
            ) {
              if (spec.name.text === "define") {
                directDefineWrites.push({
                  kind: "unknown",
                  reason: `unresolved export named "define" "${formatAstSlice(spec, sf)}"`,
                  scope: currentScope,
                  node: spec,
                });
              } else if (spec.name.text === "default") {
                if (node.moduleSpecifier) {
                  directDefineWrites.push({
                    kind: "unknown",
                    reason: `unresolved re-export of "default" "${formatAstSlice(spec, sf)}"`,
                    scope: currentScope,
                    node: spec,
                  });
                } else {
                  localDefaultExportSpecs.push({ spec, scope: currentScope });
                }
              }
            }
          }
        } else if (
          node.exportClause &&
          tsApi.isNamespaceExport(node.exportClause) &&
          node.exportClause.name &&
          (tsApi.isIdentifier(node.exportClause.name) ||
            tsApi.isStringLiteral(node.exportClause.name)) &&
          (node.exportClause.name.text === "define" || node.exportClause.name.text === "default")
        ) {
          directDefineWrites.push({
            kind: "unknown",
            reason: `unresolved namespace export named "${node.exportClause.name.text}" "${formatAstSlice(node, sf)}"`,
            scope: currentScope,
            node,
          });
        }
        if (!node.moduleSpecifier) {
          localExportDecls.push(node);
        } else if (!tsApi.isStringLiteral(node.moduleSpecifier)) {
          hasUnsafeProcessImport = true;
          directDefineWrites.push({
            kind: "unknown",
            reason: `unresolved unsafe builtin or URL import "${formatAstSlice(node.moduleSpecifier ?? node, sf)}"`,
            scope: currentScope,
            node,
          });
        } else {
          const rawSpec = node.moduleSpecifier.text;
          const normalizedForScheme = rawSpec.replace(/[\u0000-\u001f\u007f]+/g, "").trim();
          if (
            isUnsafeProcessImportSpecifier(rawSpec) ||
            DATA_URL_IMPORT_RE.test(normalizedForScheme)
          ) {
            hasUnsafeProcessImport = true;
            directDefineWrites.push({
              kind: "unknown",
              reason: `unresolved unsafe builtin or URL import "${formatAstSlice(node.moduleSpecifier, sf)}"`,
              scope: currentScope,
              node,
            });
          }
        }
      }
      return;
    }
    if (isSkippableRuntimeNode(node)) return;

    let nextScope = currentScope;
    let nextFnScope = currentFnScope;
    let nextFnNode = currentFnNode;
    let childExported = false;

    if (node === sf) {
      nextScope = rootScope;
      nextFnScope = rootScope;
      nextFnNode = null;
    } else if (isFunctionLikeNode(node)) {
      if (tsApi.isFunctionDeclaration(node) && !node.body) {
        return;
      }
      const fnScope = createLexicalScope(currentScope, true);
      const bodyScope =
        node.body && tsApi.isBlock(node.body) ? createLexicalScope(fnScope, true) : fnScope;
      if (bodyScope !== fnScope) {
        bodyScope.paramScope = fnScope;
      }
      if (tsApi.isFunctionDeclaration(node) && node.name && node.body) {
        const fnSlot = getOrCreateSlot(currentScope, node.name.text);
        fnSlot.fnDecls.push({ node, bodyScope });
        if (fnSlot.declFnOwner === undefined) fnSlot.declFnOwner = currentFnNode;
        if (hasExportModifier(node)) {
          fnSlot.isExportedDecl = true;
          if (node.parent && tsApi.isModuleBlock(node.parent)) {
            fnSlot.hasUnknownWrite = true;
            fnSlot.hasUnknownOriginWrite = true;
          }
          if (node.name.text === "define") {
            directDefineWrites.push({
              kind: "unknown",
              reason: 'unresolved exported function "define"',
              scope: currentScope,
              node,
            });
          }
        }
      } else if (tsApi.isFunctionExpression(node) && node.name && node.body) {
        const fnSlot = getOrCreateSlot(fnScope, node.name.text);
        fnSlot.fnDecls.push({ node, bodyScope });
        if (fnSlot.declFnOwner === undefined) fnSlot.declFnOwner = node;
      }
      const isCtor = tsApi.isConstructorDeclaration(node) && Boolean(node.body);
      for (const param of node.parameters) {
        recordBindingPattern(param.name, fnScope, fnScope, null, null, false, node, {
          isParam: true,
        });
        if (
          isCtor &&
          hasParamPropertyModifier(param) &&
          tsApi.isIdentifier(param.name) &&
          param.name.text === "define"
        ) {
          const pSlot = lookupSlot(fnScope, "define");
          if (pSlot) paramPropDefineSlots.add(pSlot);
        }
      }
      if (node.body && tsApi.isBlock(node.body)) {
        nodeToScope.set(node.body, bodyScope);
      }
      nextScope = fnScope;
      nextFnScope = fnScope;
      nextFnNode = node;
    } else if (tsApi.isBlock(node)) {
      nextScope = nodeToScope.get(node) ?? createLexicalScope(currentScope, false);
      if (nextScope.isFunctionScope) {
        nextFnScope = nextScope;
      }
    } else if (tsApi.isClassStaticBlockDeclaration(node) || tsApi.isModuleBlock(node)) {
      nextScope = nodeToScope.get(node) ?? createLexicalScope(currentScope, true);
      nextFnScope = nextScope;
      nextFnNode = node;
    } else if (
      tsApi.isForStatement(node) ||
      tsApi.isForOfStatement(node) ||
      tsApi.isForInStatement(node) ||
      tsApi.isCaseBlock(node)
    ) {
      nextScope = createLexicalScope(currentScope, false);
    } else if (tsApi.isCatchClause(node)) {
      nextScope = createLexicalScope(currentScope, false);
      nextScope.isCatchScope = true;
      if (node.variableDeclaration) {
        recordBindingPattern(
          node.variableDeclaration.name,
          nextScope,
          nextScope,
          null,
          null,
          false,
          currentFnNode,
          { forceUnknownOrigin: true },
        );
      }
    } else if (tsApi.isClassDeclaration(node) && node.name) {
      const clsSlot = getOrCreateSlot(currentScope, node.name.text);
      clsSlot.hasUnknownWrite = true;
      clsSlot.hasUnknownOriginWrite = true;
      clsSlot.classDecls.push(node);
      if (clsSlot.declFnOwner === undefined) clsSlot.declFnOwner = currentFnNode;
      if (hasExportModifier(node)) {
        clsSlot.isExportedDecl = true;
        if (node.name.text === "define") {
          directDefineWrites.push({
            kind: "unknown",
            reason: 'unresolved exported class "define"',
            scope: currentScope,
            node,
          });
        }
      }
    } else if (tsApi.isClassExpression(node) && node.name) {
      nextScope = createLexicalScope(currentScope, false);
      const clsSlot = getOrCreateSlot(nextScope, node.name.text);
      clsSlot.hasUnknownWrite = true;
      clsSlot.hasUnknownOriginWrite = true;
      clsSlot.classDecls.push(node);
    } else if (tsApi.isEnumDeclaration(node) && node.name) {
      const reason = `unresolved runtime enum "${formatAstSlice(node.name, sf)}"`;
      if (SENSITIVE_GLOBAL_NAMES.has(node.name.text)) {
        pushUndeclaredGlobalWrite(node.name.text, currentScope, node, reason);
      } else {
        const enumSlot = getOrCreateSlot(currentScope, node.name.text);
        enumSlot.hasUnknownWrite = true;
        enumSlot.hasUnknownOriginWrite = true;
        if (hasExportModifier(node)) enumSlot.isExportedDecl = true;
        directDefineWrites.push({
          kind: "unknown",
          reason,
          scope: currentScope,
          node,
        });
      }
      nextScope = createLexicalScope(currentScope, false);
    } else if (tsApi.isModuleDeclaration(node)) {
      const isDotted = Boolean(node.body && tsApi.isModuleDeclaration(node.body));
      if (!isInstantiatedModuleDeclaration(node) && !isDotted) {
        return;
      }
      const modNameText = node.name ? formatAstSlice(node.name, sf) : "<anonymous>";
      const reason = `unresolved runtime namespace "${modNameText}"`;
      if (node.name && tsApi.isIdentifier(node.name)) {
        if (SENSITIVE_GLOBAL_NAMES.has(node.name.text)) {
          pushUndeclaredGlobalWrite(node.name.text, currentScope, node, reason);
        } else {
          const modSlot = getOrCreateSlot(currentScope, node.name.text);
          modSlot.hasUnknownWrite = true;
          modSlot.hasUnknownOriginWrite = true;
          if (hasExportModifier(node)) modSlot.isExportedDecl = true;
          directDefineWrites.push({
            kind: "unknown",
            reason,
            scope: currentScope,
            node,
          });
        }
      } else {
        directDefineWrites.push({
          kind: "unknown",
          reason,
          scope: currentScope,
          node,
        });
      }
      if (isDotted) {
        nextScope = createLexicalScope(currentScope, true);
        nextFnScope = nextScope;
      }
    } else if (tsApi.isVariableStatement(node)) {
      childExported = hasExportModifier(node);
    } else if (tsApi.isVariableDeclarationList(node)) {
      const isBlockScoped = (node.flags & tsApi.NodeFlags.BlockScoped) !== 0;
      const stmt = node.parent;
      const isNamespaceExportedVar = Boolean(
        inExportedStmt &&
          stmt &&
          tsApi.isVariableStatement(stmt) &&
          stmt.parent &&
          tsApi.isModuleBlock(stmt.parent),
      );
      for (const decl of node.declarations) {
        recordVarDecl(decl, currentScope, currentFnScope, isBlockScoped, currentFnNode, inExportedStmt);
        if (inExportedStmt && patternHasIdentName(decl.name, "define") && !isNamespaceExportedVar) {
          directDefineWrites.push({
            kind: "unknown",
            reason: `unresolved exported binding named "define" "${formatAstSlice(decl, sf)}"`,
            scope: currentScope,
            node: decl,
          });
        }
        if (isNamespaceExportedVar) {
          if (tsApi.isIdentifier(decl.name) && decl.name.text === "define") {
            const defSlot =
              (isBlockScoped ? currentScope : currentFnScope).bindings.get("define") ??
              lookupSlot(currentScope, "define");
            if (decl.initializer) {
              directDefineWrites.push({
                kind: "expr",
                expr: decl.initializer,
                scope: currentScope,
                node: decl,
              });
              auditedDefineValueNodes.add(decl.initializer);
            } else {
              directDefineWrites.push({
                kind: "unknown",
                reason: 'unresolved namespace-exported "define" binding',
                scope: currentScope,
                node: decl,
              });
            }
            if (defSlot) resolvedDefineSlots.add(defSlot);
          } else if (
            (tsApi.isObjectBindingPattern(decl.name) || tsApi.isArrayBindingPattern(decl.name)) &&
            patternHasIdentName(decl.name, "define")
          ) {
            directDefineWrites.push({
              kind: "unknown",
              reason: 'unresolved destructured namespace-exported "define" binding',
              scope: currentScope,
              node: decl,
            });
            const defSlot =
              (isBlockScoped ? currentScope : currentFnScope).bindings.get("define") ??
              lookupSlot(currentScope, "define");
            if (defSlot) resolvedDefineSlots.add(defSlot);
          }
        }
      }
    }

    if (tsApi.isClassDeclaration(node) || tsApi.isClassExpression(node)) {
      classNodes.push({
        node,
        enclosingScope: currentScope,
        innerScope: nextScope,
      });
    }

    nodeToScope.set(node, nextScope);
    forEachScopeChild(node, (child) =>
      walkScopePass(child, nextScope, nextFnScope, nextFnNode, childExported),
    );
  }

  walkScopePass(sf, rootScope, rootScope, null, false);

  const ctx = {
    sf,
    rootScope,
    nodeToScope,
    allSlots,
    defineNamedVars,
    destructuredDefineSlots,
    paramPropDefineSlots,
    resolvedDefineSlots,
    directDefineWrites,
    auditedDefineValueNodes,
    auditedDefineObjectNodes: new Set(),
    localExportDecls,
    localDefaultExportSpecs,
    newExpressions,
    classNodes,
    superDefinePassthroughArgs,
    trackedDefineClasses: new Map(),
    pendingTargetUnmodeledChecks,
    pendingJsonParseChecks,
    pendingFromEntriesChecks,
    mutationsPassComplete: false,
    processUnsafe: hasUnsafeProcessImport || hasUnsafeProcessWrite,
    readOnlyObjectSlotCache: new Map(),
    readOnlyObjectSlotVisiting: new Set(),
    slotRefsCache: null,
    hasOnlyPlainImportMetaReadsCache: null,
    exportedSlotSetCache: null,
    lookupSlot,
  };

  function resolveTargetKeyInfo(lhs, scope) {
    if (tsApi.isPropertyAccessExpression(lhs)) {
      if (tsApi.isIdentifier(lhs.name)) {
        return {
          keyText: lhs.name.text,
          keyExpr: null,
          names: [lhs.name.text],
          complete: true,
        };
      }
      return { keyText: null, keyExpr: null, names: [], complete: true };
    }
    if (tsApi.isElementAccessExpression(lhs)) {
      const res = resolveStaticStringKeysAst(lhs.argumentExpression, scope, ctx);
      return {
        keyText: null,
        keyExpr: lhs.argumentExpression,
        names: res.keys,
        complete: res.complete,
      };
    }
    return null;
  }

  function recordTargetMutation(targetExpr, scope, node, slotWriteFn, directWriteFn, reasonPrefix) {
    const info = extractTargetBaseExprs(targetExpr, scope, ctx);
    for (const reason of info.indirectReasons) {
      directDefineWrites.push({ kind: "unknown", reason, scope, node });
    }
    for (const bc of info.bracketChecks) {
      pendingTargetBracketChecks.push({ ...bc, node });
    }
    if (info.unmodeledNodes.length > 0) {
      pendingTargetUnmodeledChecks.push({
        nodes: info.unmodeledNodes,
        node,
        reasonPrefix,
      });
    }
    for (const slot of info.slots) {
      slotWriteFn(slot);
    }
    if (info.isDirectDefine) {
      directWriteFn();
    }
  }

  function recordPropertyWriteFromAccess(lhs, valueExpr, scope, node) {
    if (tsApi.isElementAccessExpression(lhs)) {
      pendingElementWriteChecks.push({ kind: "propWrite", lhs, valueExpr, scope, node });
      recordTargetMutation(
        lhs.expression,
        scope,
        node,
        (slot) => {
          slot.propWrites.push({
            kind: "assign",
            keyText: null,
            keyExpr: lhs.argumentExpression,
            valueExpr,
            scope,
            node,
          });
        },
        () => {
          directDefineWrites.push({
            kind: "prop",
            keyText: null,
            keyExpr: lhs.argumentExpression,
            valueExpr,
            scope,
            node,
          });
        },
        `unresolved target expression in property write "${formatAstSlice(node, sf)}"`,
      );
      return;
    }
    const keyInfo = resolveTargetKeyInfo(lhs, scope);
    if (!keyInfo) return;
    if (keyInfo.names.includes("define")) {
      directDefineWrites.push({ kind: "expr", expr: valueExpr, scope, node });
      auditedDefineValueNodes.add(valueExpr);
    }
    recordTargetMutation(
      lhs.expression,
      scope,
      node,
      (slot) => {
        slot.propWrites.push({
          kind: "assign",
          keyText: keyInfo.keyText,
          keyExpr: keyInfo.keyExpr,
          valueExpr,
          scope,
          node,
        });
      },
      () => {
        directDefineWrites.push({
          kind: "prop",
          keyText: keyInfo.keyText,
          keyExpr: keyInfo.keyExpr,
          valueExpr,
          scope,
          node,
        });
      },
      `unresolved target expression in property write "${formatAstSlice(node, sf)}"`,
    );
  }

  function recordUnknownPropertyWrite(lhs, scope, node) {
    if (tsApi.isElementAccessExpression(lhs)) {
      pendingElementWriteChecks.push({ kind: "unknownWrite", lhs, valueExpr: null, scope, node });
      recordTargetMutation(
        lhs.expression,
        scope,
        node,
        (slot) => {
          slot.propWrites.push({
            kind: "unknown",
            reason: `unresolved property mutation "${formatAstSlice(node, sf)}"`,
            scope,
            node,
          });
        },
        () => {
          directDefineWrites.push({
            kind: "unknown",
            reason: `unresolved property mutation on define "${formatAstSlice(node, sf)}"`,
            scope,
            node,
          });
        },
        `unresolved target expression in mutation "${formatAstSlice(node, sf)}"`,
      );
      return;
    }
    const keyInfo = resolveTargetKeyInfo(lhs, scope);
    if (!keyInfo) return;
    if (keyInfo.names.includes("define")) {
      directDefineWrites.push({
        kind: "unknown",
        reason: `unresolved mutation to define "${formatAstSlice(node, sf)}"`,
        scope,
        node,
      });
    }
    recordTargetMutation(
      lhs.expression,
      scope,
      node,
      (slot) => {
        slot.propWrites.push({
          kind: "unknown",
          reason: `unresolved property mutation "${formatAstSlice(node, sf)}"`,
          scope,
          node,
        });
      },
      () => {
        directDefineWrites.push({
          kind: "unknown",
          reason: `unresolved property mutation on define "${formatAstSlice(node, sf)}"`,
          scope,
          node,
        });
      },
      `unresolved target expression in mutation "${formatAstSlice(node, sf)}"`,
    );
  }

  function markDestructuringTarget(targetExpr, scope, rootAssignNode, destructureCtx = null) {
    const t = unwrapTsExpr(targetExpr);
    if (!t) return;
    if (tsApi.isIdentifier(t)) {
      let slot = lookupSlot(scope, t.text);
      if (!slot) {
        if (SENSITIVE_GLOBAL_NAMES.has(t.text)) {
          pushUndeclaredGlobalWrite(t.text, scope, rootAssignNode);
          return;
        }
        slot = getOrCreateSlot(rootScope, t.text);
      }
      slot.hasUnknownWrite = true;
      if (destructureCtx && destructureCtx.isDefineProp) {
        destructuredDefineSlots.add(slot);
      } else {
        slot.hasNonDestructuredDefineUnknownWrite = true;
        if (destructureCtx && destructureCtx.baseExpr && destructureCtx.pathNodes.length > 0) {
          slot.isDestructured = true;
          slot.destructuredBindings.push({
            baseExpr: destructureCtx.baseExpr,
            pathNodes: destructureCtx.pathNodes,
            scope,
          });
        } else {
          slot.hasUnknownOriginWrite = true;
        }
      }
      return;
    }
    if (tsApi.isPropertyAccessExpression(t) || tsApi.isElementAccessExpression(t)) {
      recordUnknownPropertyWrite(t, scope, rootAssignNode);
      return;
    }
    if (tsApi.isBinaryExpression(t) && t.operatorToken.kind === tsApi.SyntaxKind.EqualsToken) {
      markDestructuringTarget(t.left, scope, rootAssignNode, destructureCtx);
      return;
    }
    if (tsApi.isArrayLiteralExpression(t)) {
      for (const el of t.elements) {
        if (tsApi.isSpreadElement(el)) {
          markDestructuringTarget(el.expression, scope, rootAssignNode, null);
        } else if (!tsApi.isOmittedExpression(el)) {
          markDestructuringTarget(el, scope, rootAssignNode, null);
        }
      }
      return;
    }
    if (tsApi.isObjectLiteralExpression(t)) {
      for (const prop of t.properties) {
        if (tsApi.isShorthandPropertyAssignment(prop)) {
          let slot = lookupSlot(scope, prop.name.text);
          if (!slot) {
            if (SENSITIVE_GLOBAL_NAMES.has(prop.name.text)) {
              pushUndeclaredGlobalWrite(prop.name.text, scope, rootAssignNode);
              continue;
            }
            slot = getOrCreateSlot(rootScope, prop.name.text);
          }
          slot.hasUnknownWrite = true;
          if (prop.name.text === "define") {
            destructuredDefineSlots.add(slot);
            if (prop.objectAssignmentInitializer) {
              directDefineWrites.push({
                kind: "expr",
                expr: prop.objectAssignmentInitializer,
                scope,
                node: prop,
              });
              auditedDefineValueNodes.add(prop.objectAssignmentInitializer);
            }
          } else {
            slot.hasNonDestructuredDefineUnknownWrite = true;
            if (destructureCtx && destructureCtx.baseExpr) {
              slot.isDestructured = true;
              slot.destructuredBindings.push({
                baseExpr: destructureCtx.baseExpr,
                pathNodes: [...destructureCtx.pathNodes, prop.name],
                scope,
              });
            } else {
              slot.hasUnknownOriginWrite = true;
            }
          }
        } else if (tsApi.isPropertyAssignment(prop)) {
          const info = resolvePropertyNameInfoAst(prop.name, scope, ctx);
          const isUnresolvedComp =
            tsApi.isComputedPropertyName(prop.name) && (!info.complete || info.keys.length === 0);
          if (isUnresolvedComp) {
            directDefineWrites.push({
              kind: "unknown",
              reason: `unresolved computed destructuring key [${formatAstSlice(prop.name.expression, sf)}]`,
              scope,
              node: prop,
            });
          }
          pendingAssignDestructChecks.push({
            prop,
            scope,
            rootAssignNode,
            alreadyFlaggedIncomplete: isUnresolvedComp,
            wasDefine: info.keys.includes("define"),
          });
          if (info.keys.includes("define")) {
            const rhs = unwrapTsExpr(prop.initializer);
            let targetInner = rhs;
            if (
              rhs &&
              tsApi.isBinaryExpression(rhs) &&
              rhs.operatorToken.kind === tsApi.SyntaxKind.EqualsToken
            ) {
              directDefineWrites.push({ kind: "expr", expr: rhs.right, scope, node: prop });
              auditedDefineValueNodes.add(rhs.right);
              targetInner = unwrapTsExpr(rhs.left);
            }
            if (targetInner && tsApi.isIdentifier(targetInner)) {
              let slot = lookupSlot(scope, targetInner.text);
              if (!slot) {
                if (SENSITIVE_GLOBAL_NAMES.has(targetInner.text)) {
                  pushUndeclaredGlobalWrite(targetInner.text, scope, rootAssignNode);
                  continue;
                }
                slot = getOrCreateSlot(rootScope, targetInner.text);
              }
              slot.hasUnknownWrite = true;
              destructuredDefineSlots.add(slot);
            } else if (
              targetInner &&
              (tsApi.isPropertyAccessExpression(targetInner) ||
                tsApi.isElementAccessExpression(targetInner))
            ) {
              directDefineWrites.push({
                kind: "unknown",
                reason: `unresolved destructuring assignment from define "${formatAstSlice(prop, sf)}"`,
                scope,
                node: prop,
              });
              recordUnknownPropertyWrite(targetInner, scope, rootAssignNode);
            } else {
              markDestructuringTarget(prop.initializer, scope, rootAssignNode, {
                isDefineProp: true,
              });
            }
          } else {
            const nextCtx =
              destructureCtx && destructureCtx.baseExpr
                ? {
                    baseExpr: destructureCtx.baseExpr,
                    pathNodes: [...destructureCtx.pathNodes, prop.name],
                  }
                : null;
            markDestructuringTarget(prop.initializer, scope, rootAssignNode, nextCtx);
          }
        } else if (tsApi.isSpreadAssignment(prop)) {
          markDestructuringTarget(prop.expression, scope, rootAssignNode, null);
        }
      }
    }
  }

  function markBoundNamesUnknown(nameNode, scope) {
    if (!nameNode) return;
    if (tsApi.isIdentifier(nameNode)) {
      const slot = lookupSlot(scope, nameNode.text);
      if (slot) {
        slot.hasUnknownWrite = true;
        slot.hasUnknownOriginWrite = true;
        slot.hasNonDestructuredDefineUnknownWrite = true;
      }
      return;
    }
    if (tsApi.isObjectBindingPattern(nameNode) || tsApi.isArrayBindingPattern(nameNode)) {
      for (const el of nameNode.elements) {
        if (tsApi.isBindingElement(el)) {
          markBoundNamesUnknown(el.name, scope);
        }
      }
    }
  }

  function handleDefineGetterSetterCall(
    targetExpr,
    keyExpr,
    fnExpr,
    allArgs,
    scope,
    node,
    isSetter = false,
  ) {
    if (!targetExpr || !keyExpr || allArgs.some((a) => tsApi.isSpreadElement(a))) {
      directDefineWrites.push({
        kind: "unknown",
        reason: `unresolved __defineGetter__/__defineSetter__ call "${formatAstSlice(node, sf)}"`,
        scope,
        node,
      });
      return;
    }
    const keyRes = resolveStaticStringKeysAst(keyExpr, scope, ctx);
    const wasDefine = keyRes.keys.includes("define");
    const wasIncomplete = !keyRes.complete || keyRes.keys.length === 0;
    const wasForbiddenMeta = keyRes.keys.some(isForbiddenMetaWriteKey);
    pendingMetaKeyChecks.push({
      keyExpr,
      scope,
      node,
      label: isSetter ? "__defineSetter__" : "__defineGetter__",
      wasDefine,
      wasIncomplete,
      wasForbiddenMeta,
      isSetter,
    });
    if (wasForbiddenMeta) {
      directDefineWrites.push({
        kind: "unknown",
        reason: `unresolved __defineGetter__/__defineSetter__ forbidden meta key [${formatAstSlice(keyExpr, sf)}]`,
        scope,
        node,
      });
    }
    if (wasDefine) {
      if (isSetter) {
        directDefineWrites.push({
          kind: "unknown",
          reason: 'unresolved "__defineSetter__" for define may mutate define',
          scope,
          node,
        });
      } else if (fnExpr) {
        directDefineWrites.push({ kind: "expr", expr: fnExpr, scope, node });
        auditedDefineValueNodes.add(fnExpr);
      } else {
        directDefineWrites.push({
          kind: "unknown",
          reason: `missing function in __defineGetter__/__defineSetter__ for define "${formatAstSlice(node, sf)}"`,
          scope,
          node,
        });
      }
    }
    if (wasIncomplete) {
      directDefineWrites.push({
        kind: "unknown",
        reason: `unresolved __defineGetter__/__defineSetter__ key [${formatAstSlice(keyExpr, sf)}]`,
        scope,
        node,
      });
    }
    recordTargetMutation(
      targetExpr,
      scope,
      node,
      (slot) => {
        slot.propWrites.push({
          kind: "defineGetter",
          keyExpr,
          fnExpr: fnExpr ?? null,
          scope,
          node,
        });
      },
      () => {
        directDefineWrites.push({
          kind: "defineGetter",
          keyExpr,
          fnExpr: fnExpr ?? null,
          scope,
          node,
        });
      },
      `unresolved target expression in __defineGetter__/__defineSetter__ "${formatAstSlice(node, sf)}"`,
    );
  }

  function walkMutationsPass(node) {
    if (!node || isSkippableRuntimeNode(node)) return;
    if (tsApi.isFunctionDeclaration(node) && !node.body) return;
    const scope = nodeToScope.get(node) ?? rootScope;

    if (tsApi.isNewExpression(node)) {
      newExpressions.push({ node, scope });
    } else if (tsApi.isForOfStatement(node) || tsApi.isForInStatement(node)) {
      if (tsApi.isVariableDeclarationList(node.initializer)) {
        for (const decl of node.initializer.declarations) {
          markBoundNamesUnknown(decl.name, scope);
        }
      } else {
        markDestructuringTarget(node.initializer, scope, node, null);
      }
    } else if (tsApi.isBinaryExpression(node)) {
      const op = node.operatorToken.kind;
      const lhs = unwrapTsExpr(node.left);
      if (lhs && isSupportedWriteAssignOp(op)) {
        if (tsApi.isIdentifier(lhs)) {
          let slot = lookupSlot(scope, lhs.text);
          if (!slot) {
            if (SENSITIVE_GLOBAL_NAMES.has(lhs.text)) {
              pushUndeclaredGlobalWrite(lhs.text, scope, node);
            } else {
              slot = getOrCreateSlot(rootScope, lhs.text);
              slot.declFnOwner = null;
              slot.hasUnknownWrite = true;
              slot.hasUnknownOriginWrite = true;
              slot.hasNonDestructuredDefineUnknownWrite = true;
              trackDefineNamedSlot(slot);
              slot.values.push({ expr: node.right, scope, node });
            }
          } else {
            slot.values.push({ expr: node.right, scope, node });
          }
        } else if (tsApi.isObjectLiteralExpression(lhs) || tsApi.isArrayLiteralExpression(lhs)) {
          const destructCtx =
            op === tsApi.SyntaxKind.EqualsToken
              ? { baseExpr: node.right, pathNodes: [] }
              : null;
          markDestructuringTarget(lhs, scope, node, destructCtx);
        } else if (tsApi.isPropertyAccessExpression(lhs) || tsApi.isElementAccessExpression(lhs)) {
          recordPropertyWriteFromAccess(lhs, node.right, scope, node);
        }
      } else if (lhs && isAnyCompoundAssignOp(op)) {
        if (tsApi.isIdentifier(lhs)) {
          let slot = lookupSlot(scope, lhs.text);
          if (!slot) {
            if (SENSITIVE_GLOBAL_NAMES.has(lhs.text)) {
              pushUndeclaredGlobalWrite(lhs.text, scope, node);
            } else {
              slot = getOrCreateSlot(rootScope, lhs.text);
              slot.hasUnknownWrite = true;
              slot.hasUnknownOriginWrite = true;
              slot.hasNonDestructuredDefineUnknownWrite = true;
            }
          } else {
            slot.hasUnknownWrite = true;
            slot.hasUnknownOriginWrite = true;
            slot.hasNonDestructuredDefineUnknownWrite = true;
          }
        } else if (tsApi.isPropertyAccessExpression(lhs) || tsApi.isElementAccessExpression(lhs)) {
          recordUnknownPropertyWrite(lhs, scope, node);
        }
      }
    } else if (
      (tsApi.isPrefixUnaryExpression(node) || tsApi.isPostfixUnaryExpression(node)) &&
      (node.operator === tsApi.SyntaxKind.PlusPlusToken ||
        node.operator === tsApi.SyntaxKind.MinusMinusToken)
    ) {
      const operand = unwrapTsExpr(node.operand);
      if (operand && tsApi.isIdentifier(operand)) {
        const slot = lookupSlot(scope, operand.text);
        if (slot) {
          slot.hasUnknownWrite = true;
          slot.hasUnknownOriginWrite = true;
          slot.hasNonDestructuredDefineUnknownWrite = true;
        }
      } else if (
        operand &&
        (tsApi.isPropertyAccessExpression(operand) || tsApi.isElementAccessExpression(operand))
      ) {
        recordUnknownPropertyWrite(operand, scope, node);
      }
    } else if (tsApi.isCallExpression(node)) {
      const callee = unwrapTsExpr(node.expression);
      const match = matchBuiltinMetaMethod(callee, scope, ctx);
      if (match) {
        if (match.mode === "indirect") {
          directDefineWrites.push({
            kind: "unknown",
            reason: `unresolved indirect ${match.root}.${match.method} call "${formatAstSlice(node, sf)}"`,
            scope,
            node,
          });
        } else {
          const args = match.argOffset > 0 ? node.arguments.slice(match.argOffset) : node.arguments;
          if (match.root === "Object" && match.method === "assign") {
            if (args.length >= 2) {
              const targetArg = args[0];
              const sources = args.slice(1);
              if (tsApi.isSpreadElement(targetArg)) {
                directDefineWrites.push({
                  kind: "unknown",
                  reason: `unresolved spread target in Object.assign "${formatAstSlice(node, sf)}"`,
                  scope,
                  node,
                });
              } else {
                recordTargetMutation(
                  targetArg,
                  scope,
                  node,
                  (slot) => {
                    slot.assignCalls.push({ sources, isDefineProperties: false, scope, node });
                  },
                  () => {
                    for (const src of sources) {
                      directDefineWrites.push({ kind: "expr", expr: src, scope, node });
                      auditedDefineValueNodes.add(src);
                    }
                  },
                  `unresolved target expression in Object.assign "${formatAstSlice(node, sf)}"`,
                );
              }
            }
          } else if (
            (match.root === "Object" && match.method === "defineProperty") ||
            (match.root === "Reflect" && match.method === "defineProperty")
          ) {
            if (args.length < 3 || args.slice(0, 3).some((a) => tsApi.isSpreadElement(a))) {
              directDefineWrites.push({
                kind: "unknown",
                reason: `unresolved ${match.root}.defineProperty call "${formatAstSlice(node, sf)}"`,
                scope,
                node,
              });
            } else {
              const targetExpr = args[0];
              const keyExpr = args[1];
              const descExpr = args[2];
              const keyRes = resolveStaticStringKeysAst(keyExpr, scope, ctx);
              const wasDefine = keyRes.keys.includes("define");
              const wasIncomplete = !keyRes.complete || keyRes.keys.length === 0;
              const wasForbiddenMeta = keyRes.keys.some(isForbiddenMetaWriteKey);
              pendingMetaKeyChecks.push({
                keyExpr,
                scope,
                node,
                label: `${match.root}.defineProperty`,
                wasDefine,
                wasIncomplete,
                wasForbiddenMeta,
              });
              if (wasForbiddenMeta) {
                directDefineWrites.push({
                  kind: "unknown",
                  reason: `unresolved ${match.root}.defineProperty forbidden meta key [${formatAstSlice(keyExpr, sf)}]`,
                  scope,
                  node,
                });
              }
              if (wasDefine) {
                directDefineWrites.push({ kind: "descriptor", descExpr, scope, node });
              }
              if (wasIncomplete) {
                directDefineWrites.push({
                  kind: "unknown",
                  reason: `unresolved ${match.root}.defineProperty key [${formatAstSlice(keyExpr, sf)}]`,
                  scope,
                  node,
                });
              }
              recordTargetMutation(
                targetExpr,
                scope,
                node,
                (slot) => {
                  slot.propWrites.push({
                    kind: "defineProperty",
                    keyExpr,
                    descExpr,
                    scope,
                    node,
                  });
                },
                () => {
                  directDefineWrites.push({
                    kind: "defineProperty",
                    keyExpr,
                    descExpr,
                    scope,
                    node,
                  });
                },
                `unresolved target expression in ${match.root}.defineProperty "${formatAstSlice(node, sf)}"`,
              );
            }
          } else if (match.root === "Object" && match.method === "defineProperties") {
            if (args.length < 2 || args.slice(0, 2).some((a) => tsApi.isSpreadElement(a))) {
              directDefineWrites.push({
                kind: "unknown",
                reason: `unresolved Object.defineProperties call "${formatAstSlice(node, sf)}"`,
                scope,
                node,
              });
            } else {
              const targetExpr = args[0];
              const propsExpr = args[1];
              recordTargetMutation(
                targetExpr,
                scope,
                node,
                (slot) => {
                  slot.assignCalls.push({
                    sources: [propsExpr],
                    isDefineProperties: true,
                    scope,
                    node,
                  });
                },
                () => {
                  directDefineWrites.push({
                    kind: "defineProperties",
                    propsExpr,
                    scope,
                    node,
                  });
                },
                `unresolved target expression in Object.defineProperties "${formatAstSlice(node, sf)}"`,
              );
              directDefineWrites.push({
                kind: "definePropertiesForDefineKey",
                propsExpr,
                scope,
                node,
              });
            }
          } else if (match.root === "Reflect" && match.method === "set") {
            if (args.length < 2 || args.slice(0, 3).some((a) => tsApi.isSpreadElement(a))) {
              directDefineWrites.push({
                kind: "unknown",
                reason: `unresolved Reflect.set call "${formatAstSlice(node, sf)}"`,
                scope,
                node,
              });
            } else {
              const targetExpr = args[0];
              const keyExpr = args[1];
              const valueExpr = args.length >= 3 ? args[2] : null;
              const keyRes = resolveStaticStringKeysAst(keyExpr, scope, ctx);
              const wasDefine = keyRes.keys.includes("define");
              const wasIncomplete = !keyRes.complete || keyRes.keys.length === 0;
              const wasForbiddenMeta = keyRes.keys.some(isForbiddenMetaWriteKey);
              pendingMetaKeyChecks.push({
                keyExpr,
                scope,
                node,
                label: "Reflect.set",
                wasDefine,
                wasIncomplete,
                wasForbiddenMeta,
              });
              if (wasForbiddenMeta) {
                directDefineWrites.push({
                  kind: "unknown",
                  reason: `unresolved Reflect.set forbidden meta key [${formatAstSlice(keyExpr, sf)}]`,
                  scope,
                  node,
                });
              }
              if (wasDefine) {
                if (valueExpr) {
                  directDefineWrites.push({ kind: "expr", expr: valueExpr, scope, node });
                  auditedDefineValueNodes.add(valueExpr);
                } else {
                  directDefineWrites.push({
                    kind: "unknown",
                    reason: `Reflect.set missing value for define "${formatAstSlice(node, sf)}"`,
                    scope,
                    node,
                  });
                }
              }
              if (wasIncomplete) {
                directDefineWrites.push({
                  kind: "unknown",
                  reason: `unresolved Reflect.set key [${formatAstSlice(keyExpr, sf)}]`,
                  scope,
                  node,
                });
              }
              recordTargetMutation(
                targetExpr,
                scope,
                node,
                (slot) => {
                  slot.propWrites.push({
                    kind: "assign",
                    keyText: null,
                    keyExpr,
                    valueExpr,
                    scope,
                    node,
                  });
                },
                () => {
                  directDefineWrites.push({
                    kind: "prop",
                    keyText: null,
                    keyExpr,
                    valueExpr,
                    scope,
                    node,
                  });
                },
                `unresolved target expression in Reflect.set "${formatAstSlice(node, sf)}"`,
              );
            }
          } else if (
            match.root === "Object.prototype" &&
            (match.method === "__defineGetter__" || match.method === "__defineSetter__")
          ) {
            if (match.mode === "direct") {
              directDefineWrites.push({
                kind: "unknown",
                reason: `unresolved unbound ${match.method} call "${formatAstSlice(node, sf)}"`,
                scope,
                node,
              });
            } else {
              const targetExpr = args.length >= 1 ? args[0] : null;
              const keyExpr = args.length >= 2 ? args[1] : null;
              const fnExpr = args.length >= 3 ? args[2] : null;
              handleDefineGetterSetterCall(
                targetExpr,
                keyExpr,
                fnExpr,
                args,
                scope,
                node,
                match.method === "__defineSetter__",
              );
            }
          } else if (match.root === "Object" && match.method === "create") {
            if (args.some((a) => tsApi.isSpreadElement(a))) {
              directDefineWrites.push({
                kind: "unknown",
                reason: `unresolved spread in Object.create call "${formatAstSlice(node, sf)}"`,
                scope,
                node,
              });
            } else if (args.length >= 2) {
              directDefineWrites.push({
                kind: "definePropertiesForDefineKey",
                propsExpr: args[1],
                scope,
                node,
              });
            }
          } else if (
            match.root === "JSON" &&
            (match.method === "parse" || match.method === "stringify")
          ) {
            if (
              args.some((a) => tsApi.isSpreadElement(a)) ||
              node.arguments.some((a) => tsApi.isSpreadElement(a))
            ) {
              directDefineWrites.push({
                kind: "unknown",
                reason: `unresolved spread in JSON.${match.method} call "${formatAstSlice(node, sf)}"`,
                scope,
                node,
              });
            } else {
              if (args.length >= 2) {
                const arg1 = unwrapCommaAndTsExpr(args[1]);
                const isSafeNullOrUndef =
                  arg1 &&
                  (arg1.kind === tsApi.SyntaxKind.NullKeyword ||
                    (tsApi.isIdentifier(arg1) &&
                      arg1.text === "undefined" &&
                      !ctx.lookupSlot(scope, "undefined")));
                if (!isSafeNullOrUndef) {
                  directDefineWrites.push({
                    kind: "unknown",
                    reason: `unresolved JSON.${match.method} callback may mutate define`,
                    scope,
                    node,
                  });
                }
              }
              if (match.method === "parse") {
                if (args.length === 0) {
                  directDefineWrites.push({
                    kind: "unknown",
                    reason: `unresolved empty JSON.parse() call "${formatAstSlice(node, sf)}"`,
                    scope,
                    node,
                  });
                } else {
                  pendingJsonParseChecks.push({ arg0: args[0], scope, node });
                }
              }
            }
          } else if (match.root === "Object" && match.method === "fromEntries") {
            const hasSpread =
              args.some((a) => tsApi.isSpreadElement(a)) ||
              node.arguments.some((a) => tsApi.isSpreadElement(a));
            let validCallThis = match.mode === "direct";
            if (!validCallThis && match.mode === "call" && node.arguments.length >= 2) {
              const thisOrigin = resolveBuiltinOriginAst(node.arguments[0], scope, ctx);
              validCallThis = Boolean(
                thisOrigin && thisOrigin.kind === "root" && thisOrigin.root === "Object",
              );
            }
            if (hasSpread || args.length !== 1 || !validCallThis) {
              directDefineWrites.push({
                kind: "unknown",
                reason: "unresolved Object.fromEntries(...) may alias or construct define keys",
                scope,
                node,
              });
            } else {
              pendingFromEntriesChecks.push({ node, arg0: args[0], scope });
            }
          } else if (
            (match.root === "Object" &&
              (match.method === "entries" ||
                match.method === "values" ||
                match.method === "getOwnPropertyDescriptor" ||
                match.method === "getOwnPropertyDescriptors" ||
                match.method === "setPrototypeOf" ||
                match.method === "getPrototypeOf")) ||
            (match.root === "Reflect" &&
              (match.method === "get" ||
                match.method === "getOwnPropertyDescriptor" ||
                match.method === "setPrototypeOf" ||
                match.method === "getPrototypeOf"))
          ) {
            directDefineWrites.push({
              kind: "unknown",
              reason: `unresolved ${match.root}.${match.method}(...) may alias or construct define keys`,
              scope,
              node,
            });
          }
        }
      } else {
        const dgDirect = matchDirectProtoGetterSetter(callee, scope, ctx);
        if (dgDirect) {
          const keyExpr = node.arguments.length >= 1 ? node.arguments[0] : null;
          const fnExpr = node.arguments.length >= 2 ? node.arguments[1] : null;
          handleDefineGetterSetterCall(
            dgDirect.targetExpr,
            keyExpr,
            fnExpr,
            node.arguments,
            scope,
            node,
            dgDirect.method === "__defineSetter__",
          );
        } else if (isReflectApplyCallWithMetaMethod(callee, node, scope, ctx)) {
          directDefineWrites.push({
            kind: "unknown",
            reason: `unresolved Reflect.apply meta-method call "${formatAstSlice(node, sf)}"`,
            scope,
            node,
          });
        }
      }
    }

    forEachRuntimeChild(node, walkMutationsPass);
  }

  walkMutationsPass(sf);
  ctx.mutationsPassComplete = true;

  for (const item of pendingElementWriteChecks) {
    const keyInfo = resolveTargetKeyInfo(item.lhs, item.scope);
    if (!keyInfo) continue;
    if (item.kind === "propWrite") {
      if (keyInfo.names.includes("define")) {
        directDefineWrites.push({
          kind: "expr",
          expr: item.valueExpr,
          scope: item.scope,
          node: item.node,
        });
        auditedDefineValueNodes.add(item.valueExpr);
      }
    } else if (item.kind === "unknownWrite") {
      if (keyInfo.names.includes("define")) {
        directDefineWrites.push({
          kind: "unknown",
          reason: `unresolved mutation to define "${formatAstSlice(item.node, sf)}"`,
          scope: item.scope,
          node: item.node,
        });
      }
    }
    if (
      (!keyInfo.complete || keyInfo.names.length === 0) &&
      !isNumericIndexExpr(item.lhs.argumentExpression)
    ) {
      directDefineWrites.push({
        kind: "unknown",
        reason: `unresolved dynamic bracket write key [${formatAstSlice(item.lhs.argumentExpression, sf)}]`,
        scope: item.scope,
        node: item.node,
      });
    }
  }

  for (const check of pendingTargetBracketChecks) {
    const e = check.expr;
    const res = e.argumentExpression
      ? resolveStaticStringKeysAst(e.argumentExpression, check.scope, ctx)
      : { keys: [], complete: false };
    if ((!res.complete || res.keys.length === 0) && !isNumericIndexExpr(e.argumentExpression)) {
      directDefineWrites.push({
        kind: "unknown",
        reason: `unresolved dynamic bracket target "${formatAstSlice(e, sf)}"`,
        scope: check.scope,
        node: check.node,
      });
    } else if (!check.wasDirectDefine && res.keys.includes("define")) {
      directDefineWrites.push({
        kind: "unknown",
        reason: `unresolved late-bound bracket define target "${formatAstSlice(e, sf)}"`,
        scope: check.scope,
        node: check.node,
      });
    }
  }

  for (const item of pendingMetaKeyChecks) {
    const res = resolveStaticStringKeysAst(item.keyExpr, item.scope, ctx);
    if ((!res.complete || res.keys.length === 0) && !item.wasIncomplete) {
      directDefineWrites.push({
        kind: "unknown",
        reason: `unresolved ${item.label} key [${formatAstSlice(item.keyExpr, sf)}]`,
        scope: item.scope,
        node: item.node,
      });
    } else if (res.keys.some(isForbiddenMetaWriteKey) && !item.wasForbiddenMeta) {
      directDefineWrites.push({
        kind: "unknown",
        reason: `unresolved ${item.label} forbidden meta key [${formatAstSlice(item.keyExpr, sf)}]`,
        scope: item.scope,
        node: item.node,
      });
    } else if (res.keys.includes("define") && !item.wasDefine) {
      directDefineWrites.push({
        kind: "unknown",
        reason: item.isSetter
          ? 'unresolved "__defineSetter__" for define may mutate define'
          : `unresolved late-bound ${item.label} define key [${formatAstSlice(item.keyExpr, sf)}]`,
        scope: item.scope,
        node: item.node,
      });
    }
  }

  for (const item of pendingAssignDestructChecks) {
    const info = resolvePropertyNameInfoAst(item.prop.name, item.scope, ctx);
    if (
      tsApi.isComputedPropertyName(item.prop.name) &&
      (!info.complete || info.keys.length === 0) &&
      !item.alreadyFlaggedIncomplete
    ) {
      directDefineWrites.push({
        kind: "unknown",
        reason: `unresolved computed destructuring key [${formatAstSlice(item.prop.name.expression, sf)}]`,
        scope: item.scope,
        node: item.prop,
      });
    }
    if (info.keys.includes("define") && !item.wasDefine) {
      directDefineWrites.push({
        kind: "unknown",
        reason: `unresolved late-bound destructuring key [${formatAstSlice(item.prop.name, sf)}]`,
        scope: item.scope,
        node: item.prop,
      });
    }
  }

  for (const item of pendingDestructuredEls) {
    const info = resolvePropertyNameInfoAst(item.propNameNode, item.evalScope, ctx);
    if (
      tsApi.isComputedPropertyName(item.propNameNode) &&
      (!info.complete || info.keys.length === 0)
    ) {
      directDefineWrites.push({
        kind: "unknown",
        reason: `unresolved computed destructuring key [${formatAstSlice(item.propNameNode.expression, sf)}]`,
        scope: item.evalScope,
        node: item.node,
      });
    }
    if (info.keys.includes("define")) {
      if (tsApi.isIdentifier(item.boundNameNode)) {
        const slot = lookupSlot(item.targetScope, item.boundNameNode.text);
        if (slot) destructuredDefineSlots.add(slot);
      }
      if (item.defaultExpr) {
        directDefineWrites.push({
          kind: "expr",
          expr: item.defaultExpr,
          scope: item.evalScope,
          node: item.node,
        });
        auditedDefineValueNodes.add(item.defaultExpr);
      }
    }
  }

  return ctx;
}

function lookupStaticObjPropExpr(objNode, propName, objScope, ctx) {
  if (propName === "undefined") return null;
  let found = false;
  let matchedExpr = null;
  for (const prop of objNode.properties) {
    if (tsApi.isSpreadAssignment(prop)) {
      return null;
    }
    if (tsApi.isPropertyAssignment(prop)) {
      const pInfo = resolvePropertyNameInfoAst(prop.name, objScope, ctx);
      if (!pInfo.complete || pInfo.keys.length === 0) return null;
      if (pInfo.keys.includes("undefined")) return null;
      if (pInfo.keys.includes(propName)) {
        if (pInfo.keys.length !== 1) return null;
        matchedExpr = prop.initializer;
        found = true;
      }
      continue;
    }
    if (tsApi.isShorthandPropertyAssignment(prop)) {
      if (prop.name.text === "undefined") return null;
      if (prop.name.text === propName) {
        matchedExpr = prop.name;
        found = true;
      }
      continue;
    }
    if (
      tsApi.isGetAccessorDeclaration(prop) ||
      tsApi.isSetAccessorDeclaration(prop) ||
      tsApi.isMethodDeclaration(prop)
    ) {
      const pInfo = resolvePropertyNameInfoAst(prop.name, objScope, ctx);
      if (!pInfo.complete || pInfo.keys.includes("undefined") || pInfo.keys.includes(propName)) {
        return null;
      }
    }
  }
  return found ? matchedExpr : null;
}

const DYNAMIC_CHAIN_STEP = Symbol("dynamic_chain_step");

function ensureSlotRefsAndExports(ctx) {
  if (ctx.slotRefsCache && ctx.exportedSlotSetCache) {
    return { allSlotRefs: ctx.slotRefsCache, exportedSlotSet: ctx.exportedSlotSetCache };
  }
  const allSlotRefs = new Map();
  const exportedSlotSet = new Set();

  for (const expDecl of ctx.localExportDecls) {
    if (expDecl.exportClause && tsApi.isNamedExports(expDecl.exportClause)) {
      for (const spec of expDecl.exportClause.elements) {
        const targetIdent = spec.propertyName ?? spec.name;
        if (targetIdent && tsApi.isIdentifier(targetIdent)) {
          const slot = ctx.lookupSlot(ctx.rootScope, targetIdent.text);
          if (slot) exportedSlotSet.add(slot);
        }
      }
    }
  }

  function walk(node) {
    if (!node || isSkippableRuntimeNode(node)) return;
    if (tsApi.isIdentifier(node) && !isNonValueIdentifierPosition(node)) {
      const scope = ctx.nodeToScope.get(node) ?? ctx.rootScope;
      const slot = ctx.lookupSlot(scope, node.text);
      if (slot) {
        let list = allSlotRefs.get(slot);
        if (!list) {
          list = [];
          allSlotRefs.set(slot, list);
        }
        list.push(node);
      }
    }
    forEachRuntimeChild(node, walk);
  }

  walk(ctx.sf);
  ctx.slotRefsCache = allSlotRefs;
  ctx.exportedSlotSetCache = exportedSlotSet;
  return { allSlotRefs, exportedSlotSet };
}

function unwrapTransparentWrappersUp(node) {
  let cur = node;
  while (
    cur &&
    cur.parent &&
    (tsApi.isParenthesizedExpression(cur.parent) ||
      tsApi.isAsExpression(cur.parent) ||
      tsApi.isSatisfiesExpression(cur.parent) ||
      tsApi.isTypeAssertionExpression(cur.parent) ||
      tsApi.isNonNullExpression(cur.parent))
  ) {
    cur = cur.parent;
  }
  return cur;
}

function isUnshadowedGlobalRootIdent(expr, name, scope, ctx) {
  const e = unwrapTsExpr(expr);
  return Boolean(e && tsApi.isIdentifier(e) && e.text === name && !ctx.lookupSlot(scope, name));
}

function isUnshadowedGlobalObjectExpr(expr, scope, ctx) {
  const e = unwrapTsExpr(expr);
  if (!e) return false;
  if (tsApi.isIdentifier(e) && e.text === "Object" && !ctx.lookupSlot(scope, "Object")) {
    return true;
  }
  if (tsApi.isPropertyAccessExpression(e) && tsApi.isIdentifier(e.name) && e.name.text === "Object") {
    const base = unwrapTsExpr(e.expression);
    if (
      base &&
      tsApi.isIdentifier(base) &&
      (base.text === "globalThis" || base.text === "global" || base.text === "self" || base.text === "window") &&
      !ctx.lookupSlot(scope, base.text)
    ) {
      return true;
    }
  }
  return false;
}

function isUnshadowedCallArg(callNode, cur, scope, ctx, checkFn) {
  if (!tsApi.isCallExpression(callNode)) return false;
  const idx = callNode.arguments.indexOf(cur);
  if (idx < 0 || callNode.arguments.some((a) => tsApi.isSpreadElement(a))) return false;
  return checkFn(unwrapTsExpr(callNode.expression), idx, callNode, scope, ctx);
}

function isUnshadowedObjectCall(callee, methodNames, scope, ctx) {
  if (!callee || !tsApi.isPropertyAccessExpression(callee) || !tsApi.isIdentifier(callee.name)) {
    return false;
  }
  if (!methodNames.includes(callee.name.text)) return false;
  return isUnshadowedGlobalObjectExpr(callee.expression, scope, ctx);
}

function isUnshadowedProcessEnv(expr, scope, ctx) {
  if (ctx.processUnsafe) return false;
  const e = unwrapTsExpr(expr);
  if (!e) return false;
  if (
    tsApi.isPropertyAccessExpression(e) &&
    tsApi.isIdentifier(e.name) &&
    e.name.text === "env"
  ) {
    const base = unwrapTsExpr(e.expression);
    if (base && tsApi.isIdentifier(base) && base.text === "process") {
      return !ctx.lookupSlot(scope, "process");
    }
    if (
      base &&
      tsApi.isPropertyAccessExpression(base) &&
      tsApi.isIdentifier(base.name) &&
      base.name.text === "process"
    ) {
      const g = unwrapTsExpr(base.expression);
      return Boolean(
        g &&
          tsApi.isIdentifier(g) &&
          (g.text === "globalThis" ||
            g.text === "global" ||
            g.text === "self" ||
            g.text === "window") &&
          !ctx.lookupSlot(scope, g.text),
      );
    }
  }
  return false;
}

const DISALLOWED_STATIC_DATA_KEYS = new Set([
  "toString",
  "valueOf",
  "toJSON",
  "__proto__",
  "constructor",
]);

function isPureStaticDataLiteralSubtree(expr, scope, ctx, depth = 0) {
  if (depth > 8) return false;
  const e = unwrapTsExpr(expr);
  if (!e) return false;
  if (
    tsApi.isStringLiteral(e) ||
    tsApi.isNoSubstitutionTemplateLiteral(e) ||
    tsApi.isNumericLiteral(e) ||
    e.kind === tsApi.SyntaxKind.TrueKeyword ||
    e.kind === tsApi.SyntaxKind.FalseKeyword ||
    e.kind === tsApi.SyntaxKind.NullKeyword
  ) {
    return true;
  }
  if (
    tsApi.isIdentifier(e) &&
    e.text === "undefined" &&
    !ctx.lookupSlot(scope, "undefined")
  ) {
    return true;
  }
  if (
    tsApi.isPrefixUnaryExpression(e) &&
    (e.operator === tsApi.SyntaxKind.PlusToken || e.operator === tsApi.SyntaxKind.MinusToken)
  ) {
    const inner = unwrapTsExpr(e.operand);
    return Boolean(inner && tsApi.isNumericLiteral(inner));
  }
  if (tsApi.isObjectLiteralExpression(e)) {
    for (const prop of e.properties) {
      if (!tsApi.isPropertyAssignment(prop)) return false;
      const info = resolvePropertyNameInfoAst(prop.name, scope, ctx);
      if (!info.complete || info.keys.length === 0) return false;
      if (info.keys.some((k) => DISALLOWED_STATIC_DATA_KEYS.has(k))) return false;
      if (!isPureStaticDataLiteralSubtree(prop.initializer, scope, ctx, depth + 1)) {
        return false;
      }
    }
    return true;
  }
  return false;
}

function isUnshadowedJsonStringifyCall(callee, scope, ctx) {
  if (!callee || !tsApi.isPropertyAccessExpression(callee) || !tsApi.isIdentifier(callee.name)) {
    return false;
  }
  return callee.name.text === "stringify" && isUnshadowedGlobalRootIdent(callee.expression, "JSON", scope, ctx);
}

function isPrimitiveLiteralExpr(expr) {
  const e = unwrapTsExpr(expr);
  if (!e) return false;
  if (
    tsApi.isStringLiteral(e) ||
    tsApi.isNoSubstitutionTemplateLiteral(e) ||
    tsApi.isNumericLiteral(e) ||
    tsApi.isBigIntLiteral(e) ||
    tsApi.isVoidExpression(e) ||
    e.kind === tsApi.SyntaxKind.TrueKeyword ||
    e.kind === tsApi.SyntaxKind.FalseKeyword ||
    e.kind === tsApi.SyntaxKind.NullKeyword
  ) {
    return true;
  }
  return false;
}

function isPrimitiveStringLiteralExpr(expr) {
  const e = unwrapTsExpr(expr);
  if (!e) return false;
  return (
    (tsApi.isStringLiteral(e) || tsApi.isNoSubstitutionTemplateLiteral(e)) &&
    typeof e.text === "string"
  );
}

function isFlatPrimitiveObjectLiteral(objNode) {
  if (!objNode || !tsApi.isObjectLiteralExpression(objNode)) return false;
  for (const prop of objNode.properties) {
    if (!tsApi.isPropertyAssignment(prop)) return false;
    if (!isPrimitiveLiteralExpr(prop.initializer)) return false;
  }
  return true;
}

function resolveObjAtChain(slot, chain, ctx, visiting = new Set()) {
  if (visiting.has(slot.id)) return null;
  if (slot.values.length !== 1) return null;
  const nextVisited = new Set(visiting);
  nextVisited.add(slot.id);
  let curExpr = unwrapTsExpr(slot.values[0].expr);
  let curScope = slot.values[0].scope;
  for (const step of chain) {
    if (step === DYNAMIC_CHAIN_STEP) return null;
    while (curExpr && tsApi.isIdentifier(curExpr)) {
      const targetSlot = ctx.lookupSlot(curScope, curExpr.text);
      if (!targetSlot || nextVisited.has(targetSlot.id) || targetSlot.values.length !== 1) {
        return null;
      }
      nextVisited.add(targetSlot.id);
      curExpr = unwrapTsExpr(targetSlot.values[0].expr);
      curScope = targetSlot.values[0].scope;
    }
    if (!curExpr || !tsApi.isObjectLiteralExpression(curExpr)) return null;
    const matched = lookupStaticObjPropExpr(curExpr, step, curScope, ctx);
    if (!matched) return null;
    curExpr = unwrapTsExpr(matched);
  }
  while (curExpr && tsApi.isIdentifier(curExpr)) {
    const targetSlot = ctx.lookupSlot(curScope, curExpr.text);
    if (!targetSlot || nextVisited.has(targetSlot.id) || targetSlot.values.length !== 1) {
      return null;
    }
    nextVisited.add(targetSlot.id);
    curExpr = unwrapTsExpr(targetSlot.values[0].expr);
    curScope = targetSlot.values[0].scope;
  }
  return curExpr ? { expr: curExpr, scope: curScope } : null;
}

function resolveChainToPrimitiveStringLeaf(slot, chain, ctx) {
  if (chain.length === 0) return false;
  if (chain.some((s) => s === DYNAMIC_CHAIN_STEP)) return false;
  const resolved = resolveObjAtChain(slot, chain, ctx);
  if (!resolved) return false;
  return isPrimitiveStringLiteralExpr(resolved.expr);
}

function isFlatPrimitiveDataObjectForSpread(slot, chain, ctx) {
  if (slot.values.length !== 1) return false;
  if (chain.length === 0) {
    const obj = unwrapTsExpr(slot.values[0].expr);
    return Boolean(obj && isFlatPrimitiveObjectLiteral(obj));
  }
  const last = chain[chain.length - 1];
  if (last === DYNAMIC_CHAIN_STEP) {
    const prefix = chain.slice(0, -1);
    const parentResolved = resolveObjAtChain(slot, prefix, ctx);
    if (!parentResolved || !tsApi.isObjectLiteralExpression(parentResolved.expr)) return false;
    if (parentResolved.expr.properties.length === 0) return false;
    for (const prop of parentResolved.expr.properties) {
      if (!tsApi.isPropertyAssignment(prop)) return false;
      if (!isFlatPrimitiveObjectLiteral(unwrapTsExpr(prop.initializer))) return false;
    }
    return true;
  }
  const resolved = resolveObjAtChain(slot, chain, ctx);
  return Boolean(resolved && isFlatPrimitiveObjectLiteral(resolved.expr));
}

function isWriteOrCallAtStep(cur) {
  const p = cur.parent;
  if (!p) return false;
  if (
    tsApi.isBinaryExpression(p) &&
    p.left === cur &&
    (isSupportedWriteAssignOp(p.operatorToken.kind) || isAnyCompoundAssignOp(p.operatorToken.kind))
  ) {
    return true;
  }
  if (
    (tsApi.isPrefixUnaryExpression(p) || tsApi.isPostfixUnaryExpression(p)) &&
    (p.operator === tsApi.SyntaxKind.PlusPlusToken ||
      p.operator === tsApi.SyntaxKind.MinusMinusToken)
  ) {
    return true;
  }
  if (tsApi.isDeleteExpression(p)) return true;
  if ((tsApi.isForOfStatement(p) || tsApi.isForInStatement(p)) && p.initializer === cur) {
    return true;
  }
  if (isInsideDestructuringTarget(cur)) return true;
  if ((tsApi.isCallExpression(p) || tsApi.isNewExpression(p)) && p.expression === cur) {
    return true;
  }
  if (tsApi.isTaggedTemplateExpression(p) && p.tag === cur) return true;
  return false;
}

function isProvablyReadOnlyObjectSlot(slot, ctx) {
  if (!slot || !ctx.mutationsPassComplete) return true;
  if (ctx.readOnlyObjectSlotCache.has(slot.id)) {
    return ctx.readOnlyObjectSlotCache.get(slot.id);
  }
  if (ctx.readOnlyObjectSlotVisiting.has(slot.id)) {
    return false;
  }

  const { allSlotRefs, exportedSlotSet } = ensureSlotRefsAndExports(ctx);
  if (
    slot.hasUnknownWrite ||
    slot.propWrites.length > 0 ||
    slot.assignCalls.length > 0 ||
    slot.fnDecls.length > 0 ||
    slot.classDecls.length > 0 ||
    slot.isExportedDecl ||
    exportedSlotSet.has(slot)
  ) {
    ctx.readOnlyObjectSlotCache.set(slot.id, false);
    return false;
  }
  const isSingleVal = slot.values.length === 1;
  if (
    !isSingleVal ||
    !isPureStaticDataLiteralSubtree(slot.values[0].expr, slot.values[0].scope, ctx, 0)
  ) {
    ctx.readOnlyObjectSlotCache.set(slot.id, false);
    return false;
  }

  ctx.readOnlyObjectSlotVisiting.add(slot.id);
  let result = true;
  try {
    const refs = allSlotRefs.get(slot) ?? [];
    for (const ref of refs) {
      let cur = unwrapTransparentWrappersUp(ref);
      const p0 = cur.parent;
      const p0Scope = (p0 ? ctx.nodeToScope.get(p0) : null) ?? ctx.rootScope;

      // (a) Direct non-escaping checks on `ref`
      if (
        p0 &&
        (tsApi.isTypeOfExpression(p0) ||
          tsApi.isVoidExpression(p0) ||
          (tsApi.isPrefixUnaryExpression(p0) && p0.operator === tsApi.SyntaxKind.ExclamationToken))
      ) {
        continue;
      }
      if (
        p0 &&
        tsApi.isBinaryExpression(p0) &&
        (p0.operatorToken.kind === tsApi.SyntaxKind.EqualsEqualsEqualsToken ||
          p0.operatorToken.kind === tsApi.SyntaxKind.ExclamationEqualsEqualsToken)
      ) {
        continue;
      }
      if (
        p0 &&
        (((tsApi.isIfStatement(p0) || tsApi.isWhileStatement(p0) || tsApi.isDoStatement(p0)) &&
          p0.expression === cur) ||
          (tsApi.isForStatement(p0) && p0.condition === cur) ||
          (tsApi.isConditionalExpression(p0) && p0.condition === cur))
      ) {
        continue;
      }
      if (
        p0 &&
        isUnshadowedCallArg(
          p0,
          cur,
          p0Scope,
          ctx,
          (callee, idx) => idx === 0 && isUnshadowedObjectCall(callee, ["hasOwn", "keys"], p0Scope, ctx),
        )
      ) {
        continue;
      }

      // (b) Walk property / element access chain checking for mutations & escapes
      const chain = [];
      let bad = false;
      while (cur) {
        if (isWriteOrCallAtStep(cur)) {
          bad = true;
          break;
        }
        const p = cur.parent;
        if (!p) break;
        if (
          (tsApi.isPropertyAccessExpression(p) || tsApi.isElementAccessExpression(p)) &&
          p.expression === cur
        ) {
          if (tsApi.isPropertyAccessExpression(p)) {
            if (!tsApi.isIdentifier(p.name)) {
              bad = true;
              break;
            }
            chain.push(p.name.text);
          } else {
            const arg = p.argumentExpression ? unwrapTsExpr(p.argumentExpression) : null;
            if (arg && isPrimitiveStringLiteralExpr(arg)) {
              chain.push(arg.text);
            } else {
              chain.push(DYNAMIC_CHAIN_STEP);
            }
          }
          cur = unwrapTransparentWrappersUp(p);
          continue;
        }
        break;
      }
      if (bad) {
        result = false;
        break;
      }

      const outerP = cur.parent;
      const outerScope = (outerP ? ctx.nodeToScope.get(outerP) : null) ?? ctx.rootScope;

      // Primitive string literal leaf (e.g. `KEYS.d`, `KEYS.a.d`) without mutation is safe
      if (resolveChainToPrimitiveStringLeaf(slot, chain, ctx)) {
        continue;
      }

      if (!outerP) continue;
      if (
        tsApi.isTypeOfExpression(outerP) ||
        tsApi.isVoidExpression(outerP) ||
        (tsApi.isPrefixUnaryExpression(outerP) &&
          outerP.operator === tsApi.SyntaxKind.ExclamationToken)
      ) {
        continue;
      }
      if (
        tsApi.isBinaryExpression(outerP) &&
        (outerP.operatorToken.kind === tsApi.SyntaxKind.EqualsEqualsEqualsToken ||
          outerP.operatorToken.kind === tsApi.SyntaxKind.ExclamationEqualsEqualsToken)
      ) {
        continue;
      }
      if (
        ((tsApi.isIfStatement(outerP) ||
          tsApi.isWhileStatement(outerP) ||
          tsApi.isDoStatement(outerP)) &&
          outerP.expression === cur) ||
        (tsApi.isForStatement(outerP) && outerP.condition === cur) ||
        (tsApi.isConditionalExpression(outerP) && outerP.condition === cur)
      ) {
        continue;
      }
      if (
        isUnshadowedCallArg(outerP, cur, outerScope, ctx, (callee, idx) => {
          if (idx === 0 && isUnshadowedObjectCall(callee, ["hasOwn", "keys"], outerScope, ctx)) {
            return true;
          }
          if (idx === 0 && isUnshadowedGlobalRootIdent(callee, "String", outerScope, ctx)) {
            return true;
          }
          if (
            idx === 0 &&
            outerP.arguments.length === 1 &&
            !tsApi.isSpreadElement(outerP.arguments[0]) &&
            isUnshadowedJsonStringifyCall(callee, outerScope, ctx)
          ) {
            return true;
          }
          return false;
        })
      ) {
        continue;
      }
      if (
        tsApi.isSpreadAssignment(outerP) &&
        outerP.expression === cur &&
        outerP.parent &&
        tsApi.isObjectLiteralExpression(outerP.parent) &&
        !isAssignmentTargetPattern(outerP.parent) &&
        isFlatPrimitiveDataObjectForSpread(slot, chain, ctx)
      ) {
        continue;
      }

      result = false;
      break;
    }
  } finally {
    ctx.readOnlyObjectSlotVisiting.delete(slot.id);
  }

  ctx.readOnlyObjectSlotCache.set(slot.id, result);
  return result;
}

function resolveStaticObjectTargetAst(expr, scope, ctx, visited = new Set()) {
  const e = unwrapTsExpr(expr);
  if (!e) return null;
  if (tsApi.isObjectLiteralExpression(e)) {
    return { kind: "obj", node: e, scope, visited };
  }
  if (tsApi.isIdentifier(e)) {
    const slot = ctx.lookupSlot(scope, e.text);
    if (!slot || slot.hasUnknownWrite || visited.has(slot.id)) return null;
    if (slot.propWrites.length > 0 || slot.assignCalls.length > 0) return null;
    if (!isProvablyReadOnlyObjectSlot(slot, ctx)) return null;
    const nextVisited = new Set(visited);
    nextVisited.add(slot.id);
    if (slot.values.length === 1 && slot.fnDecls.length === 0 && slot.classDecls.length === 0) {
      return resolveStaticObjectTargetAst(
        slot.values[0].expr,
        slot.values[0].scope,
        ctx,
        nextVisited,
      );
    }
    return null;
  }
  if (tsApi.isPropertyAccessExpression(e) || tsApi.isElementAccessExpression(e)) {
    if (e.questionDotToken) return null;
    let propName = null;
    if (tsApi.isPropertyAccessExpression(e)) {
      if (!tsApi.isIdentifier(e.name)) return null;
      propName = e.name.text;
    } else {
      if (!e.argumentExpression) return null;
      const keyRes = resolveStaticStringKeysAst(e.argumentExpression, scope, ctx, visited);
      if (!keyRes.complete || keyRes.keys.length !== 1) return null;
      propName = keyRes.keys[0];
    }
    const baseTarget = resolveStaticObjectTargetAst(e.expression, scope, ctx, visited);
    if (!baseTarget || baseTarget.kind !== "obj") return null;
    const matchedExpr = lookupStaticObjPropExpr(baseTarget.node, propName, baseTarget.scope, ctx);
    if (!matchedExpr) return null;
    return resolveStaticObjectTargetAst(matchedExpr, baseTarget.scope, ctx, baseTarget.visited);
  }
  return null;
}

function resolveStaticStringKeysAst(expr, scope, ctx, visited = new Set()) {
  const e = unwrapTsExpr(expr);
  if (!e) return { keys: [], complete: false };

  if (tsApi.isStringLiteral(e) || tsApi.isNoSubstitutionTemplateLiteral(e)) {
    return typeof e.text === "string"
      ? { keys: [e.text], complete: true }
      : { keys: [], complete: false };
  }

  if (tsApi.isTemplateExpression(e)) {
    if (typeof e.head.text !== "string") return { keys: [], complete: false };
    const partLists = [[e.head.text]];
    for (const span of e.templateSpans) {
      const exprRes = resolveStaticStringKeysAst(span.expression, scope, ctx, visited);
      if (!exprRes.complete || exprRes.keys.length === 0) {
        return { keys: [], complete: false };
      }
      partLists.push(exprRes.keys);
      if (typeof span.literal.text !== "string") return { keys: [], complete: false };
      partLists.push([span.literal.text]);
    }
    const combined = combineStaticKeyParts(partLists);
    return combined ? { keys: [...new Set(combined)], complete: true } : { keys: [], complete: false };
  }

  if (tsApi.isIdentifier(e)) {
    const slot = ctx.lookupSlot(scope, e.text);
    if (
      !slot ||
      slot.hasUnknownWrite ||
      slot.hasUninitializedOrHoistedDecl ||
      slot.fnDecls.length > 0 ||
      slot.classDecls.length > 0 ||
      slot.values.length === 0
    ) {
      return { keys: [], complete: false };
    }
    if (visited.has(slot.id)) {
      return { keys: [], complete: false };
    }
    const nextVisited = new Set(visited);
    nextVisited.add(slot.id);
    const mergedKeys = [];
    const seenKeys = new Set();
    let complete = true;
    for (const val of slot.values) {
      const res = resolveStaticStringKeysAst(val.expr, val.scope, ctx, nextVisited);
      if (!res.complete || res.keys.length === 0) {
        complete = false;
      }
      for (const k of res.keys) {
        if (!seenKeys.has(k)) {
          seenKeys.add(k);
          mergedKeys.push(k);
          if (mergedKeys.length > MAX_STATIC_KEY_COMBINATIONS) {
            return { keys: [], complete: false };
          }
        }
      }
    }
    return {
      keys: mergedKeys,
      complete: complete && mergedKeys.length > 0,
    };
  }

  if (tsApi.isBinaryExpression(e) && e.operatorToken.kind === tsApi.SyntaxKind.PlusToken) {
    const left = resolveStaticStringKeysAst(e.left, scope, ctx, visited);
    if (!left.complete || left.keys.length === 0) return { keys: [], complete: false };
    const right = resolveStaticStringKeysAst(e.right, scope, ctx, visited);
    if (!right.complete || right.keys.length === 0) return { keys: [], complete: false };
    const combined = combineStaticKeyParts([left.keys, right.keys]);
    return combined ? { keys: [...new Set(combined)], complete: true } : { keys: [], complete: false };
  }

  if (tsApi.isConditionalExpression(e)) {
    const left = resolveStaticStringKeysAst(e.whenTrue, scope, ctx, visited);
    const right = resolveStaticStringKeysAst(e.whenFalse, scope, ctx, visited);
    const merged = [...new Set([...left.keys, ...right.keys])];
    if (merged.length > MAX_STATIC_KEY_COMBINATIONS) {
      return { keys: [], complete: false };
    }
    return {
      keys: merged,
      complete: left.complete && right.complete && left.keys.length > 0 && right.keys.length > 0,
    };
  }

  if (tsApi.isPropertyAccessExpression(e) || tsApi.isElementAccessExpression(e)) {
    if (e.questionDotToken) return { keys: [], complete: false };
    let memberNames = null;
    if (tsApi.isPropertyAccessExpression(e)) {
      if (!tsApi.isIdentifier(e.name)) return { keys: [], complete: false };
      memberNames = [e.name.text];
    } else {
      if (!e.argumentExpression) return { keys: [], complete: false };
      const keyRes = resolveStaticStringKeysAst(e.argumentExpression, scope, ctx, visited);
      if (!keyRes.complete || keyRes.keys.length === 0) return { keys: [], complete: false };
      memberNames = keyRes.keys;
    }
    const target = resolveStaticObjectTargetAst(e.expression, scope, ctx, visited);
    if (!target) return { keys: [], complete: false };
    const out = [];
    const seen = new Set();
    if (target.kind === "obj") {
      for (const m of memberNames) {
        const matchedExpr = lookupStaticObjPropExpr(target.node, m, target.scope, ctx);
        if (!matchedExpr) return { keys: [], complete: false };
        const res = resolveStaticStringKeysAst(matchedExpr, target.scope, ctx, target.visited);
        if (!res.complete || res.keys.length === 0) return { keys: [], complete: false };
        for (const k of res.keys) {
          if (!seen.has(k)) {
            seen.add(k);
            out.push(k);
            if (out.length > MAX_STATIC_KEY_COMBINATIONS) return { keys: [], complete: false };
          }
        }
      }
      return out.length > 0 ? { keys: out, complete: true } : { keys: [], complete: false };
    }
  }

  return { keys: [], complete: false };
}

function resolvePropertyNameInfoAst(nameNode, scope, ctx) {
  if (!nameNode) return { keys: [], complete: true };
  if (
    tsApi.isIdentifier(nameNode) ||
    tsApi.isStringLiteral(nameNode) ||
    tsApi.isNoSubstitutionTemplateLiteral(nameNode) ||
    tsApi.isNumericLiteral(nameNode)
  ) {
    return typeof nameNode.text === "string"
      ? { keys: [nameNode.text], complete: true }
      : { keys: [], complete: false };
  }
  if (tsApi.isComputedPropertyName(nameNode)) {
    return resolveStaticStringKeysAst(nameNode.expression, scope, ctx);
  }
  if (tsApi.isPrivateIdentifier(nameNode)) {
    return { keys: [], complete: true };
  }
  return { keys: [], complete: false };
}

function resolvePropertyNamesAst(nameNode, scope, ctx) {
  return resolvePropertyNameInfoAst(nameNode, scope, ctx).keys;
}

const FAIL_CLOSED_META_METHODS = new Map([
  [
    "Object",
    new Set([
      "entries",
      "values",
      "getOwnPropertyDescriptor",
      "getOwnPropertyDescriptors",
      "setPrototypeOf",
      "getPrototypeOf",
    ]),
  ],
  [
    "Reflect",
    new Set([
      "get",
      "getOwnPropertyDescriptor",
      "setPrototypeOf",
      "getPrototypeOf",
    ]),
  ],
]);

const MODELED_ONLY_META_METHODS = new Map([
  ["Object", new Set(["assign", "defineProperty", "defineProperties", "create", "fromEntries"])],
  ["Reflect", new Set(["defineProperty", "set", "construct"])],
  ["Object.prototype", new Set(["__defineGetter__", "__defineSetter__"])],
  ["JSON", new Set(["parse", "stringify"])],
]);

const GLOBAL_IDENT_NAMES = new Set(["globalThis", "global", "self", "window"]);
const SENSITIVE_GLOBAL_NAMES = new Set([
  "Object",
  "Reflect",
  "JSON",
  "globalThis",
  "global",
  "self",
  "window",
  "Proxy",
  "eval",
  "Function",
  "fetch",
  "Response",
  "Request",
  "require",
  "module",
  "exports",
  "WebAssembly",
  "process",
  "undefined",
  "Boolean",
  "String",
]);
const FORBIDDEN_UNSHADOWED_GLOBALS = new Set([
  "Proxy",
  "eval",
  "Function",
  "fetch",
  "Response",
  "Request",
  "require",
  "module",
  "exports",
  "WebAssembly",
]);
const ALLOWED_PROCESS_READONLY_PROPS = new Set([
  "env",
  "versions",
  "version",
  "platform",
  "arch",
  "execPath",
  "argv",
  "pid",
  "ppid",
]);
const SAFE_NODE_IMPORT_RE =
  /^node:(?:path(?:\/(?:posix|win32))?|os|url|fs(?:\/promises)?|crypto|util)$/;
const SAFE_BARE_NODE_IMPORT_RE =
  /^(?:path(?:\/(?:posix|win32))?|os|url|fs(?:\/promises)?|crypto|util)$/;
const BARE_NODE_BUILTIN_ROOTS = new Set([
  "_http_agent",
  "_http_client",
  "_http_common",
  "_http_incoming",
  "_http_outgoing",
  "_http_server",
  "_stream_duplex",
  "_stream_passthrough",
  "_stream_readable",
  "_stream_transform",
  "_stream_wrap",
  "_stream_writable",
  "_tls_common",
  "_tls_wrap",
  "assert",
  "async_hooks",
  "buffer",
  "child_process",
  "cluster",
  "console",
  "constants",
  "crypto",
  "dgram",
  "diagnostics_channel",
  "dns",
  "domain",
  "events",
  "fs",
  "http",
  "http2",
  "https",
  "inspector",
  "module",
  "net",
  "os",
  "path",
  "perf_hooks",
  "process",
  "punycode",
  "querystring",
  "readline",
  "repl",
  "sea",
  "sqlite",
  "stream",
  "string_decoder",
  "sys",
  "test",
  "timers",
  "tls",
  "trace_events",
  "tty",
  "url",
  "util",
  "v8",
  "vm",
  "wasi",
  "worker_threads",
  "zlib",
]);
const HAS_URL_SCHEME_RE = /^[a-zA-Z][a-zA-Z0-9+.-]*:/;
const CONTROL_CHAR_RE = /[\u0000-\u001f\u007f]/;
const DATA_URL_IMPORT_RE = /^data:/i;

function isUnsafeProcessImportSpecifier(spec) {
  if (typeof spec !== "string" || CONTROL_CHAR_RE.test(spec)) return true;
  const trimmed = spec.trim();
  if (HAS_URL_SCHEME_RE.test(trimmed)) return !SAFE_NODE_IMPORT_RE.test(spec);
  const bareRoot = trimmed.split(/[/?#]/, 1)[0];
  if (BARE_NODE_BUILTIN_ROOTS.has(bareRoot)) return !SAFE_BARE_NODE_IMPORT_RE.test(spec);
  return false;
}
const ALLOWED_GLOBAL_PROPS = new Set([
  "globalThis",
  "global",
  "self",
  "window",
  "Object",
  "Reflect",
  "JSON",
  "process",
]);
const ALLOWED_OBJECT_PROPS = new Set([
  "hasOwn",
  "keys",
  "freeze",
  "seal",
  "preventExtensions",
  "is",
  "isFrozen",
  "isSealed",
  "isExtensible",
  "assign",
  "defineProperty",
  "defineProperties",
  "create",
  "fromEntries",
  "prototype",
]);
const ALLOWED_REFLECT_PROPS = new Set(["defineProperty", "set", "construct"]);
const ALLOWED_OBJECT_PROTO_PROPS = new Set(["__defineGetter__", "__defineSetter__"]);
const ALLOWED_JSON_PROPS = new Set(["parse", "stringify"]);
const UNCONDITIONAL_FORBIDDEN_META_PROPS = new Set([
  "constructor",
  "__proto__",
  "__lookupGetter__",
  "__lookupSetter__",
]);

function isAllowedBuiltinProp(origin, propName) {
  if (!origin || typeof propName !== "string") return false;
  if (origin.kind === "global") return ALLOWED_GLOBAL_PROPS.has(propName);
  if (origin.kind !== "root") return false;
  if (origin.root === "Object") return ALLOWED_OBJECT_PROPS.has(propName);
  if (origin.root === "Reflect") return ALLOWED_REFLECT_PROPS.has(propName);
  if (origin.root === "Object.prototype") return ALLOWED_OBJECT_PROTO_PROPS.has(propName);
  if (origin.root === "JSON") return ALLOWED_JSON_PROPS.has(propName);
  return false;
}

function isForbiddenMetaWriteKey(k) {
  return UNCONDITIONAL_FORBIDDEN_META_PROPS.has(k) || k === "prototype";
}

function isFailClosedMetaOrigin(origin) {
  if (!origin || origin.kind !== "method") return false;
  const set = FAIL_CLOSED_META_METHODS.get(origin.root);
  return Boolean(set && set.has(origin.method));
}

function isModeledOnlyMetaOrigin(origin) {
  if (!origin || origin.kind !== "method") return false;
  const set = MODELED_ONLY_META_METHODS.get(origin.root);
  return Boolean(set && set.has(origin.method));
}

function stepBuiltinOriginProperty(origin, propName) {
  if (!origin || typeof propName !== "string") return null;
  if (origin.kind === "global") {
    if (
      propName === "globalThis" ||
      propName === "global" ||
      propName === "self" ||
      propName === "window"
    ) {
      return { kind: "global" };
    }
    if (propName === "Object") return { kind: "root", root: "Object" };
    if (propName === "Reflect") return { kind: "root", root: "Reflect" };
    if (propName === "JSON") return { kind: "root", root: "JSON" };
    return null;
  }
  if (origin.kind === "root") {
    if (origin.root === "Object") {
      if (
        propName === "assign" ||
        propName === "defineProperty" ||
        propName === "defineProperties" ||
        propName === "create" ||
        propName === "fromEntries" ||
        propName === "entries" ||
        propName === "values" ||
        propName === "getOwnPropertyDescriptor" ||
        propName === "getOwnPropertyDescriptors" ||
        propName === "setPrototypeOf" ||
        propName === "getPrototypeOf"
      ) {
        return { kind: "method", root: "Object", method: propName };
      }
      if (propName === "prototype") {
        return { kind: "root", root: "Object.prototype" };
      }
      return null;
    }
    if (origin.root === "Reflect") {
      if (
        propName === "defineProperty" ||
        propName === "set" ||
        propName === "get" ||
        propName === "construct" ||
        propName === "getOwnPropertyDescriptor" ||
        propName === "setPrototypeOf" ||
        propName === "getPrototypeOf"
      ) {
        return { kind: "method", root: "Reflect", method: propName };
      }
      return null;
    }
    if (origin.root === "JSON") {
      if (propName === "parse" || propName === "stringify") {
        return { kind: "method", root: "JSON", method: propName };
      }
      return null;
    }
    if (origin.root === "Object.prototype") {
      if (propName === "__defineGetter__" || propName === "__defineSetter__") {
        return { kind: "method", root: "Object.prototype", method: propName };
      }
      return null;
    }
  }
  return null;
}

function sameBuiltinOrigin(a, b) {
  if (!a || !b || a.kind !== b.kind) return false;
  if (a.kind === "global") return true;
  if (a.kind === "root") return a.root === b.root;
  if (a.kind === "method") return a.root === b.root && a.method === b.method;
  return false;
}

function resolveStaticMemberNameAst(expr, scope, ctx) {
  if (!expr) return null;
  if (tsApi.isPropertyAccessExpression(expr)) {
    return tsApi.isIdentifier(expr.name) ? { base: expr.expression, prop: expr.name.text } : null;
  }
  if (tsApi.isElementAccessExpression(expr) && expr.argumentExpression) {
    const res = resolveStaticStringKeysAst(expr.argumentExpression, scope, ctx);
    if (res.complete && res.keys.length === 1) {
      return { base: expr.expression, prop: res.keys[0] };
    }
  }
  return null;
}

function resolveBuiltinOriginAst(expr, scope, ctx, visited = new Set()) {
  const e = unwrapCommaAndTsExpr(expr);
  if (!e) return null;

  if (tsApi.isIdentifier(e)) {
    const name = e.text;
    const slot = ctx.lookupSlot(scope, name);
    if (!slot) {
      if (name === "globalThis" || name === "global" || name === "self" || name === "window") {
        return { kind: "global" };
      }
      if (name === "Object") return { kind: "root", root: "Object" };
      if (name === "Reflect") return { kind: "root", root: "Reflect" };
      if (name === "JSON") return { kind: "root", root: "JSON" };
      return null;
    }
    if (slot.hasUnknownOriginWrite) return null;
    if (slot.values.length === 0 && slot.destructuredBindings.length === 0) return null;
    if (visited.has(slot.id)) return null;
    const nextVisited = new Set(visited);
    nextVisited.add(slot.id);
    let agreed = null;
    for (const val of slot.values) {
      const origin = resolveBuiltinOriginAst(val.expr, val.scope, ctx, nextVisited);
      if (!origin) return null;
      if (!agreed) agreed = origin;
      else if (!sameBuiltinOrigin(agreed, origin)) return null;
    }
    for (const db of slot.destructuredBindings) {
      if (!db.baseExpr || !db.pathNodes || db.pathNodes.length === 0) return null;
      let curOrigin = resolveBuiltinOriginAst(db.baseExpr, db.scope, ctx, nextVisited);
      if (!curOrigin) return null;
      for (const pNode of db.pathNodes) {
        const info = resolvePropertyNameInfoAst(pNode, db.scope, ctx);
        if (!info.complete || info.keys.length !== 1) return null;
        curOrigin = stepBuiltinOriginProperty(curOrigin, info.keys[0]);
        if (!curOrigin) return null;
      }
      if (!agreed) agreed = curOrigin;
      else if (!sameBuiltinOrigin(agreed, curOrigin)) return null;
    }
    return agreed;
  }

  const mem = resolveStaticMemberNameAst(e, scope, ctx);
  if (mem) {
    const baseOrigin = resolveBuiltinOriginAst(mem.base, scope, ctx, visited);
    const stepped = stepBuiltinOriginProperty(baseOrigin, mem.prop);
    if (stepped) return stepped;
    if (mem.prop === "__defineGetter__" || mem.prop === "__defineSetter__") {
      const unwrappedBase = unwrapCommaAndTsExpr(mem.base);
      if (unwrappedBase && tsApi.isObjectLiteralExpression(unwrappedBase)) {
        return { kind: "method", root: "Object.prototype", method: mem.prop };
      }
    }
  }

  return null;
}

function matchBuiltinMetaMethod(callee, scope, ctx) {
  const c = unwrapCommaAndTsExpr(callee);
  if (!c) return null;

  const mem = resolveStaticMemberNameAst(c, scope, ctx);
  if (mem && (mem.prop === "call" || mem.prop === "apply" || mem.prop === "bind")) {
    const baseOrigin = resolveBuiltinOriginAst(mem.base, scope, ctx);
    if (baseOrigin && baseOrigin.kind === "method") {
      const callOffset = baseOrigin.root === "Object.prototype" ? 0 : 1;
      return mem.prop === "call"
        ? { root: baseOrigin.root, method: baseOrigin.method, argOffset: callOffset, mode: "call" }
        : { root: baseOrigin.root, method: baseOrigin.method, argOffset: 0, mode: "indirect" };
    }
    const innerC = unwrapCommaAndTsExpr(mem.base);
    const innerMem = resolveStaticMemberNameAst(innerC, scope, ctx);
    if (
      innerMem &&
      (innerMem.prop === "__defineGetter__" || innerMem.prop === "__defineSetter__")
    ) {
      return mem.prop === "call"
        ? { root: "Object.prototype", method: innerMem.prop, argOffset: 0, mode: "call" }
        : { root: "Object.prototype", method: innerMem.prop, argOffset: 0, mode: "indirect" };
    }
  }

  const directOrigin = resolveBuiltinOriginAst(c, scope, ctx);
  if (directOrigin && directOrigin.kind === "method") {
    return {
      root: directOrigin.root,
      method: directOrigin.method,
      argOffset: 0,
      mode: "direct",
    };
  }

  return null;
}

function matchDirectProtoGetterSetter(callee, scope, ctx) {
  const c = unwrapCommaAndTsExpr(callee);
  if (!c) return null;
  const mem = resolveStaticMemberNameAst(c, scope, ctx);
  if (!mem || (mem.prop !== "__defineGetter__" && mem.prop !== "__defineSetter__")) {
    return null;
  }
  const baseOrigin = resolveBuiltinOriginAst(mem.base, scope, ctx);
  if (baseOrigin && baseOrigin.kind === "root" && baseOrigin.root === "Object.prototype") {
    return null;
  }
  return { method: mem.prop, targetExpr: mem.base };
}

function isReflectApplyCallWithMetaMethod(callee, callNode, scope, ctx) {
  const c = unwrapCommaAndTsExpr(callee);
  if (!c) return false;
  const mem = resolveStaticMemberNameAst(c, scope, ctx);
  if (!mem || mem.prop !== "apply") return false;
  const baseOrigin = resolveBuiltinOriginAst(mem.base, scope, ctx);
  if (!baseOrigin || baseOrigin.kind !== "root" || baseOrigin.root !== "Reflect") return false;
  if (!callNode.arguments || callNode.arguments.length === 0) return false;
  return Boolean(matchBuiltinMetaMethod(callNode.arguments[0], scope, ctx));
}

function isDirectDefineAccessExpr(expr, scope, ctx) {
  const e = unwrapTsExpr(expr);
  if (!e) return false;
  if (tsApi.isPropertyAccessExpression(e)) {
    return tsApi.isIdentifier(e.name) && e.name.text === "define";
  }
  if (tsApi.isElementAccessExpression(e) && e.argumentExpression) {
    return resolveStaticStringKeysAst(e.argumentExpression, scope, ctx).keys.includes("define");
  }
  return false;
}

function extractTargetBaseExprs(expr, scope, ctx) {
  const slots = [];
  const seenSlots = new Set();
  const indirectReasons = [];
  const unmodeledNodes = [];
  const bracketChecks = [];
  let isDirectDefine = false;

  function addSlot(slot) {
    if (slot && !seenSlots.has(slot.id)) {
      seenSlots.add(slot.id);
      slots.push(slot);
    }
  }

  function visitTarget(node, curScope) {
    const e = unwrapTsExpr(node);
    if (!e) return;

    if (tsApi.isIdentifier(e)) {
      const slot = ctx.lookupSlot(curScope, e.text);
      if (slot) addSlot(slot);
      return;
    }

    if (isDirectDefineAccessExpr(e, curScope, ctx)) {
      isDirectDefine = true;
      if (tsApi.isElementAccessExpression(e)) {
        bracketChecks.push({ expr: e, scope: curScope, wasDirectDefine: true });
        const res = e.argumentExpression
          ? resolveStaticStringKeysAst(e.argumentExpression, curScope, ctx)
          : { keys: [], complete: false };
        if (!res.complete && !isNumericIndexExpr(e.argumentExpression)) {
          indirectReasons.push(`unresolved dynamic bracket target "${formatAstSlice(e, ctx.sf)}"`);
        }
      }
      return;
    }

    if (tsApi.isElementAccessExpression(e)) {
      bracketChecks.push({ expr: e, scope: curScope, wasDirectDefine: false });
      const res = e.argumentExpression
        ? resolveStaticStringKeysAst(e.argumentExpression, curScope, ctx)
        : { keys: [], complete: false };
      if (!res.complete && !isNumericIndexExpr(e.argumentExpression)) {
        indirectReasons.push(`unresolved dynamic bracket target "${formatAstSlice(e, ctx.sf)}"`);
        return;
      }
    }

    if (tsApi.isConditionalExpression(e)) {
      visitTarget(e.whenTrue, curScope);
      visitTarget(e.whenFalse, curScope);
      return;
    }

    if (tsApi.isBinaryExpression(e)) {
      const op = e.operatorToken.kind;
      if (
        isSupportedWriteAssignOp(op) ||
        op === tsApi.SyntaxKind.BarBarToken ||
        op === tsApi.SyntaxKind.QuestionQuestionToken
      ) {
        visitTarget(e.left, curScope);
        visitTarget(e.right, curScope);
        return;
      }
      if (
        op === tsApi.SyntaxKind.AmpersandAmpersandToken ||
        op === tsApi.SyntaxKind.CommaToken
      ) {
        visitTarget(e.right, curScope);
        return;
      }
    }

    if (tsApi.isCallExpression(e)) {
      const callee = unwrapTsExpr(e.expression);
      const match = matchBuiltinMetaMethod(callee, curScope, ctx);
      if (match) {
        if (match.mode === "indirect") {
          indirectReasons.push(
            `unresolved indirect ${match.root}.${match.method} target "${formatAstSlice(e, ctx.sf)}"`,
          );
          return;
        }
        if (
          match.root === "Object" &&
          (match.method === "assign" ||
            match.method === "defineProperty" ||
            match.method === "defineProperties")
        ) {
          const args = match.argOffset > 0 ? e.arguments.slice(match.argOffset) : e.arguments;
          if (args.length >= 1 && !tsApi.isSpreadElement(args[0])) {
            visitTarget(args[0], curScope);
            return;
          }
          indirectReasons.push(`unresolved target call "${formatAstSlice(e, ctx.sf)}"`);
          return;
        }
      }
    }

    unmodeledNodes.push(e);
  }

  visitTarget(expr, scope);
  return { slots, isDirectDefine, indirectReasons, unmodeledNodes, bracketChecks };
}

function isAssignmentTargetPattern(node) {
  let cur = node;
  while (cur && cur.parent) {
    const p = cur.parent;
    if (
      tsApi.isParenthesizedExpression(p) ||
      tsApi.isAsExpression(p) ||
      tsApi.isSatisfiesExpression(p) ||
      tsApi.isTypeAssertionExpression(p) ||
      tsApi.isNonNullExpression(p)
    ) {
      cur = p;
      continue;
    }
    if (tsApi.isBinaryExpression(p)) {
      return (
        p.operatorToken.kind === tsApi.SyntaxKind.EqualsToken &&
        unwrapTsExpr(p.left) === unwrapTsExpr(cur)
      );
    }
    if (tsApi.isForOfStatement(p) || tsApi.isForInStatement(p)) {
      return unwrapTsExpr(p.initializer) === unwrapTsExpr(cur);
    }
    if (tsApi.isPropertyAssignment(p) && p.initializer === cur && p.parent) {
      cur = p.parent;
      continue;
    }
    if (
      (tsApi.isSpreadAssignment(p) || tsApi.isSpreadElement(p)) &&
      p.expression === cur &&
      p.parent
    ) {
      cur = p.parent;
      continue;
    }
    if (tsApi.isArrayLiteralExpression(p)) {
      cur = p;
      continue;
    }
    break;
  }
  return false;
}

function extractKeysFromFunctionBodyAst(
  fnNode,
  bodyScope,
  ctx,
  outKeys,
  visited,
  unresolved = null,
  { markReturnNodesAsDefineValues = false } = {},
) {
  const body = fnNode.body;
  if (!body) {
    if (unresolved) {
      unresolved.push("local define helper function has no analyzable return expression");
    }
    return;
  }
  if (!tsApi.isBlock(body)) {
    if (markReturnNodesAsDefineValues) ctx.auditedDefineValueNodes.add(body);
    extractKeysFromDefineAst(body, bodyScope, ctx, outKeys, visited, unresolved);
    return;
  }

  let foundReturn = false;
  function walkBody(node, currentScope) {
    if (!node || isSkippableRuntimeNode(node)) return;
    if (node !== body && isFunctionOrClassBoundary(node)) return;
    const activeScope = ctx.nodeToScope.get(node) ?? currentScope;
    if (tsApi.isReturnStatement(node)) {
      if (node.expression) {
        foundReturn = true;
        if (markReturnNodesAsDefineValues) ctx.auditedDefineValueNodes.add(node.expression);
        extractKeysFromDefineAst(node.expression, activeScope, ctx, outKeys, visited, unresolved);
      }
      return;
    }
    forEachRuntimeChild(node, (child) => walkBody(child, activeScope));
  }
  walkBody(body, bodyScope);

  if (!foundReturn && unresolved) {
    unresolved.push("local define helper function has no analyzable return expression");
  }
}

function auditFunctionReturningDescriptor(fnNode, scope, ctx, outKeys, visited, unresolved) {
  const body = fnNode.body;
  if (!body) {
    if (unresolved) {
      unresolved.push(`unresolved define descriptor getter "${formatAstSlice(fnNode, ctx.sf)}"`);
    }
    return;
  }
  if (!tsApi.isBlock(body)) {
    auditDescriptorObjectAsDefine(body, scope, ctx, outKeys, visited, unresolved);
    return;
  }
  let foundReturn = false;
  function walkBody(node, currentScope) {
    if (!node || isSkippableRuntimeNode(node)) return;
    if (node !== body && isFunctionOrClassBoundary(node)) return;
    const activeScope = ctx.nodeToScope.get(node) ?? currentScope;
    if (tsApi.isReturnStatement(node)) {
      if (node.expression) {
        foundReturn = true;
        auditDescriptorObjectAsDefine(node.expression, activeScope, ctx, outKeys, visited, unresolved);
      }
      return;
    }
    forEachRuntimeChild(node, (child) => walkBody(child, activeScope));
  }
  walkBody(body, scope);
  if (!foundReturn && unresolved) {
    unresolved.push(`define descriptor getter has no return "${formatAstSlice(fnNode, ctx.sf)}"`);
  }
}

function auditDescriptorObjectAsDefine(descExpr, scope, ctx, outKeys, visited, unresolved) {
  const d = unwrapCommaAndTsExpr(descExpr);
  if (!d) {
    if (unresolved) unresolved.push("unresolved define descriptor");
    return;
  }
  if (tsApi.isConditionalExpression(d)) {
    auditDescriptorObjectAsDefine(d.whenTrue, scope, ctx, outKeys, visited, unresolved);
    auditDescriptorObjectAsDefine(d.whenFalse, scope, ctx, outKeys, visited, unresolved);
    return;
  }
  if (tsApi.isBinaryExpression(d)) {
    const op = d.operatorToken.kind;
    if (
      op === tsApi.SyntaxKind.BarBarToken ||
      op === tsApi.SyntaxKind.QuestionQuestionToken ||
      op === tsApi.SyntaxKind.QuestionQuestionEqualsToken ||
      op === tsApi.SyntaxKind.BarBarEqualsToken ||
      op === tsApi.SyntaxKind.AmpersandAmpersandEqualsToken
    ) {
      auditDescriptorObjectAsDefine(d.left, scope, ctx, outKeys, visited, unresolved);
      auditDescriptorObjectAsDefine(d.right, scope, ctx, outKeys, visited, unresolved);
      return;
    }
    if (op === tsApi.SyntaxKind.AmpersandAmpersandToken || op === tsApi.SyntaxKind.EqualsToken) {
      auditDescriptorObjectAsDefine(d.right, scope, ctx, outKeys, visited, unresolved);
      return;
    }
  }
  if (tsApi.isIdentifier(d)) {
    const slot = ctx.lookupSlot(scope, d.text);
    if (
      !slot ||
      slot.hasUnknownWrite ||
      (slot.values.length === 0 && slot.propWrites.length === 0 && slot.assignCalls.length === 0)
    ) {
      if (unresolved) {
        unresolved.push(`unresolved define descriptor identifier "${d.text}"`);
      }
      return;
    }
    if (visited.has(slot.id)) return;
    const nextVisited = new Set(visited);
    nextVisited.add(slot.id);
    for (const val of slot.values) {
      auditDescriptorObjectAsDefine(val.expr, val.scope, ctx, outKeys, nextVisited, unresolved);
    }
    for (const pw of slot.propWrites) {
      if (pw.kind === "unknown") {
        if (unresolved) unresolved.push(pw.reason || `unresolved descriptor write "${d.text}"`);
      } else if (pw.kind === "assign" || pw.kind === "prop") {
        const keyRes = pw.keyText
          ? { keys: [pw.keyText], complete: true }
          : pw.keyExpr
            ? resolveStaticStringKeysAst(pw.keyExpr, pw.scope, ctx)
            : { keys: [], complete: false };
        if (!keyRes.complete || keyRes.keys.length === 0) {
          if (unresolved) unresolved.push(`unresolved descriptor property write "${d.text}"`);
        } else {
          if (
            keyRes.keys.includes("set") &&
            !isNullOrUndefinedLiteralExpr(pw.valueExpr, pw.scope, ctx) &&
            unresolved
          ) {
            unresolved.push(`unresolved "set" accessor in define descriptor "${d.text}" may mutate define`);
          }
          if (keyRes.keys.includes("value") || keyRes.keys.includes("get")) {
            if (pw.valueExpr) {
              ctx.auditedDefineValueNodes.add(pw.valueExpr);
              extractKeysFromDefineAst(pw.valueExpr, pw.scope, ctx, outKeys, nextVisited, unresolved);
            } else if (unresolved) {
              unresolved.push(`unresolved descriptor property value "${d.text}"`);
            }
          }
        }
      } else if (unresolved) {
        unresolved.push(`unresolved meta mutation on descriptor "${d.text}"`);
      }
    }
    for (const ac of slot.assignCalls) {
      if (ac.isDefineProperties) {
        if (unresolved) unresolved.push(`unresolved defineProperties on descriptor "${d.text}"`);
      } else {
        for (const src of ac.sources) {
          auditDescriptorObjectAsDefine(src, ac.scope, ctx, outKeys, nextVisited, unresolved);
        }
      }
    }
    return;
  }
  if (tsApi.isCallExpression(d)) {
    const match = matchBuiltinMetaMethod(unwrapTsExpr(d.expression), scope, ctx);
    if (
      match &&
      (match.mode === "direct" || match.mode === "call") &&
      match.root === "Object" &&
      match.method === "assign"
    ) {
      const args = match.argOffset > 0 ? d.arguments.slice(match.argOffset) : d.arguments;
      if (args.length > 0 && !args.some((a) => tsApi.isSpreadElement(a))) {
        let anySucceeded = false;
        for (const arg of args) {
          const argUnwrapped = unwrapCommaAndTsExpr(arg);
          if (
            argUnwrapped &&
            tsApi.isObjectLiteralExpression(argUnwrapped) &&
            argUnwrapped.properties.length === 0
          ) {
            continue;
          }
          anySucceeded = true;
          auditDescriptorObjectAsDefine(arg, scope, ctx, outKeys, visited, unresolved);
        }
        if (anySucceeded) return;
      }
    }
    if (unresolved) {
      unresolved.push(`unresolved define descriptor call "${formatAstSlice(d, ctx.sf)}"`);
    }
    return;
  }
  if (!tsApi.isObjectLiteralExpression(d)) {
    if (unresolved) {
      unresolved.push(
        `unresolved define descriptor "${descExpr ? formatAstSlice(descExpr, ctx.sf) : "<missing>"}"`,
      );
    }
    return;
  }
  let auditedGetterOrValue = false;
  for (const prop of d.properties) {
    if (tsApi.isSpreadAssignment(prop)) {
      if (unresolved) {
        unresolved.push(`unresolved spread in define descriptor "${formatAstSlice(prop, ctx.sf)}"`);
      }
      continue;
    }
    if (tsApi.isShorthandPropertyAssignment(prop)) {
      if (prop.name.text === "value" || prop.name.text === "get") {
        auditedGetterOrValue = true;
        ctx.auditedDefineValueNodes.add(prop.name);
        extractKeysFromDefineAst(prop.name, scope, ctx, outKeys, visited, unresolved);
        if (prop.name.text === "get") {
          auditCallableExprThisUsage(prop.name, scope, ctx, unresolved);
        }
      } else if (prop.name.text === "set") {
        if (unresolved) {
          unresolved.push(`unresolved "set" accessor in define descriptor "${formatAstSlice(prop, ctx.sf)}" may mutate define`);
        }
        auditCallableExprThisUsage(prop.name, scope, ctx, unresolved);
      }
      continue;
    }
    if (
      tsApi.isPropertyAssignment(prop) ||
      tsApi.isGetAccessorDeclaration(prop) ||
      tsApi.isMethodDeclaration(prop)
    ) {
      const info = resolvePropertyNameInfoAst(prop.name, scope, ctx);
      if (!info.complete || info.keys.length === 0) {
        if (unresolved) {
          unresolved.push(`unresolved property in define descriptor "${formatAstSlice(prop, ctx.sf)}"`);
        }
        continue;
      }
      const hasValue = info.keys.includes("value");
      const hasGet = info.keys.includes("get");
      const hasSet = info.keys.includes("set");
      if (hasSet && unresolved) {
        if (
          !tsApi.isPropertyAssignment(prop) ||
          !isNullOrUndefinedLiteralExpr(prop.initializer, scope, ctx)
        ) {
          unresolved.push(
            `unresolved "set" accessor in define descriptor "${formatAstSlice(prop, ctx.sf)}" may mutate define`,
          );
        }
      }
      if (!hasValue && !hasGet) {
        if (hasSet) {
          if (tsApi.isPropertyAssignment(prop)) {
            auditCallableExprThisUsage(prop.initializer, scope, ctx, unresolved);
          } else {
            auditDefineAccessorThisUsage(prop, ctx, unresolved);
            if (tsApi.isGetAccessorDeclaration(prop)) {
              const ownerScope = ctx.nodeToScope.get(prop) ?? scope;
              const bodyScope =
                prop.body && tsApi.isBlock(prop.body)
                  ? ctx.nodeToScope.get(prop.body) ?? ownerScope
                  : ownerScope;
              auditFunctionReturnedCallablesThisUsage(prop, bodyScope, ctx, unresolved);
            }
          }
        }
        continue;
      }
      auditedGetterOrValue = true;
      if (tsApi.isPropertyAssignment(prop)) {
        ctx.auditedDefineValueNodes.add(prop.initializer);
        extractKeysFromDefineAst(prop.initializer, scope, ctx, outKeys, visited, unresolved);
        if (hasGet || hasSet) {
          auditCallableExprThisUsage(prop.initializer, scope, ctx, unresolved);
        } else {
          const init = unwrapTsExpr(prop.initializer);
          if (init && tsApi.isFunctionExpression(init)) {
            auditDefineAccessorThisUsage(init, ctx, unresolved);
          }
        }
      } else {
        auditDefineAccessorThisUsage(prop, ctx, unresolved);
        const ownerScope = ctx.nodeToScope.get(prop) ?? scope;
        const bodyScope =
          prop.body && tsApi.isBlock(prop.body)
            ? ctx.nodeToScope.get(prop.body) ?? ownerScope
            : ownerScope;
        if (tsApi.isGetAccessorDeclaration(prop) && (hasGet || hasSet)) {
          auditFunctionReturnedCallablesThisUsage(prop, bodyScope, ctx, unresolved);
        }
        extractKeysFromFunctionBodyAst(prop, bodyScope, ctx, outKeys, visited, unresolved, {
          markReturnNodesAsDefineValues: true,
        });
      }
    } else if (tsApi.isSetAccessorDeclaration(prop)) {
      const info = resolvePropertyNameInfoAst(prop.name, scope, ctx);
      if ((!info.complete || info.keys.length === 0 || info.keys.includes("set")) && unresolved) {
        unresolved.push(
          `unresolved "set" accessor in define descriptor "${formatAstSlice(prop, ctx.sf)}" may mutate define`,
        );
      }
      auditDefineAccessorThisUsage(prop, ctx, unresolved);
    }
  }
  if (!auditedGetterOrValue && unresolved) {
    unresolved.push(`define descriptor has no analyzable value or getter "${formatAstSlice(d, ctx.sf)}"`);
  }
}

function auditDefineCoercionDescriptorValue(expr, scope, ctx, unresolved, visited = new Set()) {
  if (!expr || !unresolved) return;
  const d = unwrapCommaAndTsExpr(expr);
  if (!d) return;
  if (tsApi.isConditionalExpression(d)) {
    auditDefineCoercionDescriptorValue(d.whenTrue, scope, ctx, unresolved, visited);
    auditDefineCoercionDescriptorValue(d.whenFalse, scope, ctx, unresolved, visited);
    return;
  }
  if (tsApi.isBinaryExpression(d)) {
    const op = d.operatorToken.kind;
    if (
      op === tsApi.SyntaxKind.BarBarToken ||
      op === tsApi.SyntaxKind.QuestionQuestionToken ||
      op === tsApi.SyntaxKind.QuestionQuestionEqualsToken ||
      op === tsApi.SyntaxKind.BarBarEqualsToken ||
      op === tsApi.SyntaxKind.AmpersandAmpersandEqualsToken
    ) {
      auditDefineCoercionDescriptorValue(d.left, scope, ctx, unresolved, visited);
      auditDefineCoercionDescriptorValue(d.right, scope, ctx, unresolved, visited);
      return;
    }
    if (op === tsApi.SyntaxKind.AmpersandAmpersandToken || op === tsApi.SyntaxKind.EqualsToken) {
      auditDefineCoercionDescriptorValue(d.right, scope, ctx, unresolved, visited);
      return;
    }
  }
  if (tsApi.isIdentifier(d)) {
    const slot = ctx.lookupSlot(scope, d.text);
    if (
      !slot ||
      slot.hasUnknownWrite ||
      (slot.values.length === 0 && slot.propWrites.length === 0 && slot.assignCalls.length === 0)
    ) {
      unresolved.push(`unresolved coercion descriptor "${d.text}" may mutate "this"`);
      return;
    }
    if (visited.has(slot.id)) return;
    const nextVisited = new Set(visited);
    nextVisited.add(slot.id);
    for (const val of slot.values) {
      auditDefineCoercionDescriptorValue(val.expr, val.scope, ctx, unresolved, nextVisited);
    }
    for (const pw of slot.propWrites) {
      if (pw.kind === "unknown") {
        unresolved.push(pw.reason || `unresolved descriptor write on "${d.text}"`);
      } else if (pw.kind === "assign" || pw.kind === "prop") {
        const keyRes =
          typeof pw.keyText === "string"
            ? { keys: [pw.keyText], complete: true }
            : pw.keyExpr
              ? resolveStaticStringKeysAst(pw.keyExpr, pw.scope, ctx)
              : { keys: [], complete: false };
        if (!keyRes.complete || keyRes.keys.length === 0 || keyRes.keys.includes("value")) {
          auditCallableExprThisUsage(pw.valueExpr, pw.scope, ctx, unresolved, nextVisited);
        }
        if (!keyRes.complete || keyRes.keys.length === 0 || keyRes.keys.includes("get")) {
          auditReturnedCoercionFromCallableExpr(
            pw.valueExpr,
            pw.scope,
            ctx,
            unresolved,
            nextVisited,
          );
        }
      } else {
        unresolved.push(`unresolved meta mutation on descriptor "${d.text}"`);
      }
    }
    for (const ac of slot.assignCalls) {
      if (ac.isDefineProperties) {
        unresolved.push(`unresolved defineProperties on descriptor "${d.text}"`);
      } else {
        for (const src of ac.sources) {
          auditDefineCoercionDescriptorValue(src, ac.scope, ctx, unresolved, nextVisited);
        }
      }
    }
    return;
  }
  if (tsApi.isObjectLiteralExpression(d)) {
    for (const prop of d.properties) {
      if (tsApi.isSpreadAssignment(prop)) {
        auditDefineCoercionDescriptorValue(prop.expression, scope, ctx, unresolved, visited);
        continue;
      }
      if (tsApi.isShorthandPropertyAssignment(prop)) {
        if (prop.name.text === "value") {
          auditCallableExprThisUsage(prop.name, scope, ctx, unresolved, visited);
        } else if (prop.name.text === "get") {
          auditReturnedCoercionFromCallableExpr(prop.name, scope, ctx, unresolved, visited);
        }
        continue;
      }
      if (
        tsApi.isPropertyAssignment(prop) ||
        tsApi.isGetAccessorDeclaration(prop) ||
        tsApi.isMethodDeclaration(prop)
      ) {
        const info = resolvePropertyNameInfoAst(prop.name, scope, ctx);
        const isIncomplete = !info.complete || info.keys.length === 0;
        if (isIncomplete || info.keys.includes("value")) {
          if (tsApi.isPropertyAssignment(prop)) {
            auditCallableExprThisUsage(prop.initializer, scope, ctx, unresolved, visited);
          } else if (tsApi.isGetAccessorDeclaration(prop)) {
            const ownerScope = ctx.nodeToScope.get(prop) ?? scope;
            const bodyScope =
              prop.body && tsApi.isBlock(prop.body)
                ? ctx.nodeToScope.get(prop.body) ?? ownerScope
                : ownerScope;
            auditFunctionReturnedCallablesThisUsage(prop, bodyScope, ctx, unresolved, visited);
          } else {
            auditDefineAccessorThisUsage(prop, ctx, unresolved);
          }
        }
        if (isIncomplete || info.keys.includes("get")) {
          if (tsApi.isPropertyAssignment(prop)) {
            auditReturnedCoercionFromCallableExpr(prop.initializer, scope, ctx, unresolved, visited);
          } else if (tsApi.isMethodDeclaration(prop)) {
            const ownerScope = ctx.nodeToScope.get(prop) ?? scope;
            const bodyScope =
              prop.body && tsApi.isBlock(prop.body)
                ? ctx.nodeToScope.get(prop.body) ?? ownerScope
                : ownerScope;
            auditFunctionReturnedCallablesThisUsage(prop, bodyScope, ctx, unresolved, visited);
          } else if (tsApi.isGetAccessorDeclaration(prop)) {
            unresolved.push(
              `unresolved coercion descriptor getter "${formatAstSlice(prop, ctx.sf)}" may return a "this"-mutating callback`,
            );
          }
        }
      }
    }
    return;
  }
  unresolved.push(`unresolved coercion descriptor "${formatAstSlice(d, ctx.sf)}" may mutate "this"`);
}

function auditDefineKeyAndDescriptorWrite(keyExpr, descExpr, scope, ctx, outKeys, unresolved) {
  const { keys: resolvedKeys, complete } = resolveStaticStringKeysAst(keyExpr, scope, ctx);
  for (const k of resolvedKeys) {
    if (T3CODE_DEFINE_KEY_RE.test(k)) outKeys.add(k);
  }
  if ((!complete || resolvedKeys.length === 0) && unresolved) {
    unresolved.push(
      `unresolved defineProperty key [${keyExpr ? formatAstSlice(keyExpr, ctx.sf) : "<missing>"}]`,
    );
  }
  const d = unwrapTsExpr(descExpr);
  if (!d || !tsApi.isObjectLiteralExpression(d)) {
    if (unresolved) {
      unresolved.push(
        `unresolved defineProperty descriptor "${descExpr ? formatAstSlice(descExpr, ctx.sf) : "<missing>"}"`,
      );
    }
    return;
  }
  for (const prop of d.properties) {
    if (tsApi.isSpreadAssignment(prop) && unresolved) {
      unresolved.push(`unresolved spread in defineProperty descriptor "${formatAstSlice(prop, ctx.sf)}"`);
    }
  }
  auditDefineDescriptorThisUsage(d, scope, ctx, unresolved);
  if (resolvedKeys.some((k) => IMPLICIT_COERCION_CALLBACK_PROPS.has(k))) {
    auditDefineCoercionDescriptorValue(d, scope, ctx, unresolved);
  }
}

function auditMetaDescriptorForDefineDescriptor(descExpr, scope, ctx, outKeys, visited, unresolved) {
  const d = unwrapCommaAndTsExpr(descExpr);
  if (!d || !tsApi.isObjectLiteralExpression(d)) {
    if (unresolved) {
      unresolved.push(
        `unresolved meta-descriptor for define "${descExpr ? formatAstSlice(descExpr, ctx.sf) : "<missing>"}"`,
      );
    }
    return;
  }
  let found = false;
  for (const prop of d.properties) {
    if (tsApi.isSpreadAssignment(prop)) {
      if (unresolved) {
        unresolved.push(`unresolved spread in meta-descriptor "${formatAstSlice(prop, ctx.sf)}"`);
      }
      continue;
    }
    if (tsApi.isShorthandPropertyAssignment(prop)) {
      if (prop.name.text === "value") {
        found = true;
        auditDescriptorObjectAsDefine(prop.name, scope, ctx, outKeys, visited, unresolved);
      } else if (prop.name.text === "get") {
        found = true;
        if (unresolved) {
          unresolved.push(`unresolved meta-descriptor getter "${formatAstSlice(prop, ctx.sf)}"`);
        }
      }
      continue;
    }
    if (
      tsApi.isPropertyAssignment(prop) ||
      tsApi.isGetAccessorDeclaration(prop) ||
      tsApi.isMethodDeclaration(prop)
    ) {
      const info = resolvePropertyNameInfoAst(prop.name, scope, ctx);
      if (!info.complete || info.keys.length === 0) {
        if (unresolved) {
          unresolved.push(`unresolved property in meta-descriptor "${formatAstSlice(prop, ctx.sf)}"`);
        }
        continue;
      }
      if (!info.keys.includes("value") && !info.keys.includes("get")) continue;
      found = true;
      if (tsApi.isPropertyAssignment(prop)) {
        if (info.keys.includes("value")) {
          auditDescriptorObjectAsDefine(prop.initializer, scope, ctx, outKeys, visited, unresolved);
        } else {
          const fnInit = unwrapTsExpr(prop.initializer);
          if (fnInit && (tsApi.isArrowFunction(fnInit) || tsApi.isFunctionExpression(fnInit))) {
            const bScope =
              fnInit.body && tsApi.isBlock(fnInit.body)
                ? ctx.nodeToScope.get(fnInit.body) ?? scope
                : ctx.nodeToScope.get(fnInit) ?? scope;
            auditFunctionReturningDescriptor(fnInit, bScope, ctx, outKeys, visited, unresolved);
          } else if (unresolved) {
            unresolved.push(`unresolved meta-descriptor getter "${formatAstSlice(prop, ctx.sf)}"`);
          }
        }
      } else {
        const ownerScope = ctx.nodeToScope.get(prop) ?? scope;
        const bScope =
          prop.body && tsApi.isBlock(prop.body)
            ? ctx.nodeToScope.get(prop.body) ?? ownerScope
            : ownerScope;
        auditFunctionReturningDescriptor(prop, bScope, ctx, outKeys, visited, unresolved);
      }
    }
  }
  if (!found && unresolved) {
    unresolved.push(`unresolved meta-descriptor for define "${formatAstSlice(d, ctx.sf)}"`);
  }
}

function auditMetaDefinePropertiesForDefineKey(propsExpr, scope, ctx, outKeys, visited, unresolved) {
  const p = unwrapCommaAndTsExpr(propsExpr);
  if (!p || !tsApi.isObjectLiteralExpression(p)) {
    if (unresolved) {
      unresolved.push(
        `unresolved meta defineProperties argument "${propsExpr ? formatAstSlice(propsExpr, ctx.sf) : "<missing>"}"`,
      );
    }
    return;
  }
  for (const prop of p.properties) {
    if (tsApi.isSpreadAssignment(prop)) {
      auditMetaDefinePropertiesForDefineKey(prop.expression, scope, ctx, outKeys, visited, unresolved);
      continue;
    }
    if (tsApi.isShorthandPropertyAssignment(prop)) {
      if (prop.name.text === "define") {
        auditMetaDescriptorForDefineDescriptor(prop.name, scope, ctx, outKeys, visited, unresolved);
      }
      continue;
    }
    if (
      tsApi.isPropertyAssignment(prop) ||
      tsApi.isGetAccessorDeclaration(prop) ||
      tsApi.isSetAccessorDeclaration(prop) ||
      tsApi.isMethodDeclaration(prop)
    ) {
      const info = resolvePropertyNameInfoAst(prop.name, scope, ctx);
      if (!info.complete || info.keys.length === 0) {
        if (unresolved) {
          unresolved.push(
            `unresolved computed meta defineProperties key [${formatAstSlice(prop.name, ctx.sf)}]`,
          );
        }
        continue;
      }
      if (info.keys.includes("define")) {
        if (tsApi.isPropertyAssignment(prop)) {
          auditMetaDescriptorForDefineDescriptor(
            prop.initializer,
            scope,
            ctx,
            outKeys,
            visited,
            unresolved,
          );
        } else if (unresolved) {
          unresolved.push(`unresolved meta define descriptor "${formatAstSlice(prop, ctx.sf)}"`);
        }
      }
    }
  }
}

function auditDefinePropertiesForDefineKey(propsExpr, scope, ctx, outKeys, visited, unresolved) {
  const p = unwrapCommaAndTsExpr(propsExpr);
  if (!p) {
    if (unresolved) unresolved.push("unresolved defineProperties expression");
    return;
  }

  if (tsApi.isConditionalExpression(p)) {
    auditDefinePropertiesForDefineKey(p.whenTrue, scope, ctx, outKeys, visited, unresolved);
    auditDefinePropertiesForDefineKey(p.whenFalse, scope, ctx, outKeys, visited, unresolved);
    return;
  }

  if (tsApi.isBinaryExpression(p)) {
    const op = p.operatorToken.kind;
    if (
      op === tsApi.SyntaxKind.BarBarToken ||
      op === tsApi.SyntaxKind.QuestionQuestionToken ||
      op === tsApi.SyntaxKind.QuestionQuestionEqualsToken ||
      op === tsApi.SyntaxKind.BarBarEqualsToken ||
      op === tsApi.SyntaxKind.AmpersandAmpersandEqualsToken
    ) {
      auditDefinePropertiesForDefineKey(p.left, scope, ctx, outKeys, visited, unresolved);
      auditDefinePropertiesForDefineKey(p.right, scope, ctx, outKeys, visited, unresolved);
      return;
    }
    if (op === tsApi.SyntaxKind.AmpersandAmpersandToken || op === tsApi.SyntaxKind.EqualsToken) {
      auditDefinePropertiesForDefineKey(p.right, scope, ctx, outKeys, visited, unresolved);
      return;
    }
  }

  if (tsApi.isIdentifier(p)) {
    const slot = ctx.lookupSlot(scope, p.text);
    if (
      !slot ||
      slot.hasUnknownWrite ||
      (slot.values.length === 0 && slot.propWrites.length === 0 && slot.assignCalls.length === 0)
    ) {
      if (unresolved) {
        unresolved.push(`unresolved defineProperties identifier "${p.text}"`);
      }
      return;
    }
    if (visited.has(slot.id)) return;
    const nextVisited = new Set(visited);
    nextVisited.add(slot.id);
    for (const val of slot.values) {
      auditDefinePropertiesForDefineKey(val.expr, val.scope, ctx, outKeys, nextVisited, unresolved);
    }
    for (const pw of slot.propWrites) {
      if (pw.kind === "unknown") {
        if (unresolved) {
          unresolved.push(pw.reason || `unresolved property write on defineProperties "${p.text}"`);
        }
      } else if (pw.kind === "assign" || pw.kind === "prop") {
        const keyRes =
          typeof pw.keyText === "string"
            ? { keys: [pw.keyText], complete: true }
            : pw.keyExpr
              ? resolveStaticStringKeysAst(pw.keyExpr, pw.scope, ctx)
              : { keys: [], complete: false };
        if (!keyRes.complete || keyRes.keys.length === 0) {
          if (unresolved) {
            unresolved.push(
              `unresolved computed defineProperties key [${pw.keyExpr ? formatAstSlice(pw.keyExpr, ctx.sf) : p.text}]`,
            );
          }
        } else if (keyRes.keys.includes("define")) {
          if (pw.valueExpr) {
            auditDescriptorObjectAsDefine(pw.valueExpr, pw.scope, ctx, outKeys, nextVisited, unresolved);
          } else if (unresolved) {
            unresolved.push(`unresolved define descriptor assignment on "${p.text}"`);
          }
        }
      } else if (pw.kind === "defineProperty") {
        const keyRes = resolveStaticStringKeysAst(pw.keyExpr, pw.scope, ctx);
        if (!keyRes.complete || keyRes.keys.length === 0) {
          if (unresolved) {
            unresolved.push(
              `unresolved defineProperty key on defineProperties [${formatAstSlice(pw.keyExpr, ctx.sf)}]`,
            );
          }
        } else if (keyRes.keys.includes("define")) {
          auditMetaDescriptorForDefineDescriptor(
            pw.descExpr,
            pw.scope,
            ctx,
            outKeys,
            nextVisited,
            unresolved,
          );
        }
      } else if (pw.kind === "defineGetter") {
        const keyRes = resolveStaticStringKeysAst(pw.keyExpr, pw.scope, ctx);
        if (!keyRes.complete || keyRes.keys.length === 0) {
          if (unresolved) {
            unresolved.push(
              `unresolved __defineGetter__ key on defineProperties [${formatAstSlice(pw.keyExpr, ctx.sf)}]`,
            );
          }
        } else if (keyRes.keys.includes("define")) {
          const fnInit = pw.fnExpr ? unwrapTsExpr(pw.fnExpr) : null;
          if (fnInit && (tsApi.isArrowFunction(fnInit) || tsApi.isFunctionExpression(fnInit))) {
            const bScope =
              fnInit.body && tsApi.isBlock(fnInit.body)
                ? ctx.nodeToScope.get(fnInit.body) ?? pw.scope
                : ctx.nodeToScope.get(fnInit) ?? pw.scope;
            auditFunctionReturningDescriptor(fnInit, bScope, ctx, outKeys, nextVisited, unresolved);
          } else if (unresolved) {
            unresolved.push(`unresolved define getter on defineProperties "${p.text}"`);
          }
        }
      }
    }
    for (const ac of slot.assignCalls) {
      if (ac.isDefineProperties) {
        for (const src of ac.sources) {
          auditMetaDefinePropertiesForDefineKey(src, ac.scope, ctx, outKeys, nextVisited, unresolved);
        }
      } else {
        for (const src of ac.sources) {
          auditDefinePropertiesForDefineKey(src, ac.scope, ctx, outKeys, nextVisited, unresolved);
        }
      }
    }
    return;
  }

  if (tsApi.isCallExpression(p)) {
    const match = matchBuiltinMetaMethod(unwrapTsExpr(p.expression), scope, ctx);
    if (match && (match.mode === "direct" || match.mode === "call")) {
      const args = match.argOffset > 0 ? p.arguments.slice(match.argOffset) : p.arguments;
      if (
        match.root === "Object" &&
        match.method === "assign" &&
        args.length > 0 &&
        !args.some((a) => tsApi.isSpreadElement(a))
      ) {
        for (const arg of args) {
          auditDefinePropertiesForDefineKey(arg, scope, ctx, outKeys, visited, unresolved);
        }
        return;
      }
      if (
        match.root === "Object" &&
        match.method === "defineProperty" &&
        args.length >= 3 &&
        !args.slice(0, 3).some((a) => tsApi.isSpreadElement(a))
      ) {
        auditDefinePropertiesForDefineKey(args[0], scope, ctx, outKeys, visited, unresolved);
        const keyRes = resolveStaticStringKeysAst(args[1], scope, ctx);
        if (!keyRes.complete || keyRes.keys.length === 0) {
          if (unresolved) {
            unresolved.push(`unresolved defineProperty key [${formatAstSlice(args[1], ctx.sf)}]`);
          }
        } else if (keyRes.keys.includes("define")) {
          auditMetaDescriptorForDefineDescriptor(args[2], scope, ctx, outKeys, visited, unresolved);
        }
        return;
      }
      if (
        match.root === "Object" &&
        match.method === "defineProperties" &&
        args.length >= 2 &&
        !args.slice(0, 2).some((a) => tsApi.isSpreadElement(a))
      ) {
        auditDefinePropertiesForDefineKey(args[0], scope, ctx, outKeys, visited, unresolved);
        auditMetaDefinePropertiesForDefineKey(args[1], scope, ctx, outKeys, visited, unresolved);
        return;
      }
    }
    if (unresolved) {
      unresolved.push(`unresolved defineProperties call "${formatAstSlice(p, ctx.sf)}"`);
    }
    return;
  }

  if (!tsApi.isObjectLiteralExpression(p)) {
    if (unresolved) {
      unresolved.push(`unresolved defineProperties argument "${formatAstSlice(p, ctx.sf)}"`);
    }
    return;
  }

  for (const prop of p.properties) {
    if (tsApi.isSpreadAssignment(prop)) {
      auditDefinePropertiesForDefineKey(prop.expression, scope, ctx, outKeys, visited, unresolved);
      continue;
    }
    if (tsApi.isShorthandPropertyAssignment(prop)) {
      if (prop.name.text === "define") {
        auditDescriptorObjectAsDefine(prop.name, scope, ctx, outKeys, visited, unresolved);
      }
      continue;
    }
    if (tsApi.isPropertyAssignment(prop)) {
      const info = resolvePropertyNameInfoAst(prop.name, scope, ctx);
      if (!info.complete || info.keys.length === 0) {
        if (unresolved) {
          unresolved.push(
            `unresolved computed defineProperties key [${formatAstSlice(prop.name, ctx.sf)}]`,
          );
        }
      } else if (info.keys.includes("define")) {
        auditDescriptorObjectAsDefine(prop.initializer, scope, ctx, outKeys, visited, unresolved);
      }
      continue;
    }
    if (tsApi.isGetAccessorDeclaration(prop)) {
      const info = resolvePropertyNameInfoAst(prop.name, scope, ctx);
      if (!info.complete || info.keys.length === 0) {
        if (unresolved) {
          unresolved.push(
            `unresolved computed defineProperties getter [${formatAstSlice(prop.name, ctx.sf)}]`,
          );
        }
      } else if (info.keys.includes("define")) {
        const ownerScope = ctx.nodeToScope.get(prop) ?? scope;
        const bScope =
          prop.body && tsApi.isBlock(prop.body)
            ? ctx.nodeToScope.get(prop.body) ?? ownerScope
            : ownerScope;
        auditFunctionReturningDescriptor(prop, bScope, ctx, outKeys, visited, unresolved);
      }
      continue;
    }
    if (tsApi.isMethodDeclaration(prop) || tsApi.isSetAccessorDeclaration(prop)) {
      const info = resolvePropertyNameInfoAst(prop.name, scope, ctx);
      if (!info.complete || info.keys.length === 0) {
        if (unresolved) {
          unresolved.push(
            `unresolved computed defineProperties member [${formatAstSlice(prop.name, ctx.sf)}]`,
          );
        }
      } else if (info.keys.includes("define")) {
        if (unresolved) {
          unresolved.push(`unresolved define descriptor "${formatAstSlice(prop, ctx.sf)}"`);
        }
      }
    }
  }
}

function extractKeysFromDefinePropertiesAst(propsExpr, scope, ctx, outKeys, visited, unresolved) {
  const p = unwrapCommaAndTsExpr(propsExpr);
  if (!p) {
    if (unresolved) unresolved.push("unresolved defineProperties expression");
    return;
  }
  if (tsApi.isConditionalExpression(p)) {
    extractKeysFromDefinePropertiesAst(p.whenTrue, scope, ctx, outKeys, visited, unresolved);
    extractKeysFromDefinePropertiesAst(p.whenFalse, scope, ctx, outKeys, visited, unresolved);
    return;
  }
  if (tsApi.isBinaryExpression(p)) {
    const op = p.operatorToken.kind;
    if (
      op === tsApi.SyntaxKind.BarBarToken ||
      op === tsApi.SyntaxKind.QuestionQuestionToken ||
      op === tsApi.SyntaxKind.QuestionQuestionEqualsToken ||
      op === tsApi.SyntaxKind.BarBarEqualsToken ||
      op === tsApi.SyntaxKind.AmpersandAmpersandEqualsToken
    ) {
      extractKeysFromDefinePropertiesAst(p.left, scope, ctx, outKeys, visited, unresolved);
      extractKeysFromDefinePropertiesAst(p.right, scope, ctx, outKeys, visited, unresolved);
      return;
    }
    if (op === tsApi.SyntaxKind.AmpersandAmpersandToken || op === tsApi.SyntaxKind.EqualsToken) {
      extractKeysFromDefinePropertiesAst(p.right, scope, ctx, outKeys, visited, unresolved);
      return;
    }
  }
  if (tsApi.isIdentifier(p)) {
    const slot = ctx.lookupSlot(scope, p.text);
    if (
      !slot ||
      slot.hasUnknownWrite ||
      (slot.values.length === 0 && slot.propWrites.length === 0 && slot.assignCalls.length === 0)
    ) {
      if (unresolved) {
        unresolved.push(`unresolved defineProperties identifier "${p.text}"`);
      }
      return;
    }
    if (visited.has(slot.id)) return;
    const nextVisited = new Set(visited);
    nextVisited.add(slot.id);
    for (const val of slot.values) {
      extractKeysFromDefinePropertiesAst(
        val.expr,
        val.scope,
        ctx,
        outKeys,
        nextVisited,
        unresolved,
      );
    }
    for (const pw of slot.propWrites) {
      auditPropWrite(pw, ctx, outKeys, unresolved);
    }
    for (const ac of slot.assignCalls) {
      for (const src of ac.sources) {
        extractKeysFromDefinePropertiesAst(src, ac.scope, ctx, outKeys, nextVisited, unresolved);
      }
    }
    return;
  }
  if (tsApi.isCallExpression(p)) {
    const match = matchBuiltinMetaMethod(unwrapTsExpr(p.expression), scope, ctx);
    if (match && (match.mode === "direct" || match.mode === "call")) {
      const args = match.argOffset > 0 ? p.arguments.slice(match.argOffset) : p.arguments;
      if (
        match.root === "Object" &&
        match.method === "assign" &&
        args.length > 0 &&
        !args.some((a) => tsApi.isSpreadElement(a))
      ) {
        for (const arg of args) {
          extractKeysFromDefinePropertiesAst(arg, scope, ctx, outKeys, visited, unresolved);
        }
        return;
      }
      if (
        match.root === "Object" &&
        match.method === "defineProperty" &&
        args.length >= 3 &&
        !args.slice(0, 3).some((a) => tsApi.isSpreadElement(a))
      ) {
        extractKeysFromDefinePropertiesAst(args[0], scope, ctx, outKeys, visited, unresolved);
        auditDefineKeyAndDescriptorWrite(args[1], args[2], scope, ctx, outKeys, unresolved);
        return;
      }
      if (
        match.root === "Object" &&
        match.method === "defineProperties" &&
        args.length >= 2 &&
        !args.slice(0, 2).some((a) => tsApi.isSpreadElement(a))
      ) {
        extractKeysFromDefinePropertiesAst(args[0], scope, ctx, outKeys, visited, unresolved);
        extractKeysFromDefinePropertiesAst(args[1], scope, ctx, outKeys, visited, unresolved);
        return;
      }
    }
    if (unresolved) {
      unresolved.push(`unresolved defineProperties call "${formatAstSlice(p, ctx.sf)}"`);
    }
    return;
  }
  if (!tsApi.isObjectLiteralExpression(p)) {
    if (unresolved) {
      unresolved.push(`unresolved defineProperties argument "${formatAstSlice(p, ctx.sf)}"`);
    }
    return;
  }
  for (const prop of p.properties) {
    if (tsApi.isSpreadAssignment(prop)) {
      extractKeysFromDefinePropertiesAst(
        prop.expression,
        scope,
        ctx,
        outKeys,
        visited,
        unresolved,
      );
      continue;
    }
    if (tsApi.isPropertyAssignment(prop)) {
      const info = resolvePropertyNameInfoAst(prop.name, scope, ctx);
      for (const k of info.keys) {
        if (T3CODE_DEFINE_KEY_RE.test(k)) outKeys.add(k);
      }
      if ((!info.complete || info.keys.length === 0) && unresolved) {
        unresolved.push(
          `unresolved computed defineProperties key [${formatAstSlice(prop.name, ctx.sf)}]`,
        );
      }
      const init = unwrapTsExpr(prop.initializer);
      if (init && tsApi.isFunctionExpression(init)) {
        auditDefineAccessorThisUsage(init, ctx, unresolved);
      } else {
        auditDefineDescriptorThisUsage(prop.initializer, scope, ctx, unresolved);
        if (info.keys.some((k) => IMPLICIT_COERCION_CALLBACK_PROPS.has(k))) {
          auditDefineCoercionDescriptorValue(prop.initializer, scope, ctx, unresolved);
        }
      }
      continue;
    }
    if (tsApi.isGetAccessorDeclaration(prop) || tsApi.isSetAccessorDeclaration(prop) || tsApi.isMethodDeclaration(prop)) {
      const info = resolvePropertyNameInfoAst(prop.name, scope, ctx);
      for (const k of info.keys) {
        if (T3CODE_DEFINE_KEY_RE.test(k)) outKeys.add(k);
      }
      if ((!info.complete || info.keys.length === 0) && unresolved) {
        unresolved.push(
          `unresolved computed defineProperties getter/method [${formatAstSlice(prop.name, ctx.sf)}]`,
        );
      }
      if (tsApi.isGetAccessorDeclaration(prop) && unresolved) {
        unresolved.push(
          `unresolved getter descriptor in defineProperties "${formatAstSlice(prop, ctx.sf)}"`,
        );
      }
      auditDefineAccessorThisUsage(prop, ctx, unresolved);
      continue;
    }
    if (tsApi.isShorthandPropertyAssignment(prop)) {
      if (T3CODE_DEFINE_KEY_RE.test(prop.name.text)) {
        outKeys.add(prop.name.text);
      }
      auditDefineDescriptorThisUsage(prop.name, scope, ctx, unresolved);
      if (IMPLICIT_COERCION_CALLBACK_PROPS.has(prop.name.text)) {
        auditDefineCoercionDescriptorValue(prop.name, scope, ctx, unresolved);
      }
    }
  }
}

function auditPropWrite(pw, ctx, outKeys, unresolved) {
  if (pw.kind === "assign" || pw.kind === "prop") {
    if (typeof pw.keyText === "string") {
      if (T3CODE_DEFINE_KEY_RE.test(pw.keyText)) {
        outKeys.add(pw.keyText);
      }
      if (IMPLICIT_COERCION_CALLBACK_PROPS.has(pw.keyText)) {
        auditCallableExprThisUsage(pw.valueExpr, pw.scope, ctx, unresolved);
      }
    } else if (pw.keyExpr) {
      const { keys: resolvedKeys, complete } = resolveStaticStringKeysAst(
        pw.keyExpr,
        pw.scope,
        ctx,
      );
      for (const k of resolvedKeys) {
        if (T3CODE_DEFINE_KEY_RE.test(k)) outKeys.add(k);
      }
      if (resolvedKeys.some((k) => IMPLICIT_COERCION_CALLBACK_PROPS.has(k))) {
        auditCallableExprThisUsage(pw.valueExpr, pw.scope, ctx, unresolved);
      }
      if ((!complete || resolvedKeys.length === 0) && unresolved) {
        unresolved.push(`unresolved computed define key [${formatAstSlice(pw.keyExpr, ctx.sf)}]`);
      }
    }
  } else if (pw.kind === "defineProperty") {
    auditDefineKeyAndDescriptorWrite(pw.keyExpr, pw.descExpr, pw.scope, ctx, outKeys, unresolved);
  } else if (pw.kind === "defineGetter") {
    if (pw.keyExpr) {
      const { keys: resolvedKeys, complete } = resolveStaticStringKeysAst(
        pw.keyExpr,
        pw.scope,
        ctx,
      );
      for (const k of resolvedKeys) {
        if (T3CODE_DEFINE_KEY_RE.test(k)) outKeys.add(k);
      }
      if ((!complete || resolvedKeys.length === 0) && unresolved) {
        unresolved.push(
          `unresolved __defineGetter__/__defineSetter__ key [${formatAstSlice(pw.keyExpr, ctx.sf)}]`,
        );
      }
    }
    if (!pw.fnExpr) {
      if (unresolved) {
        unresolved.push(
          `missing function in __defineGetter__/__defineSetter__ "${formatAstSlice(pw.node, ctx.sf)}"`,
        );
      }
    } else {
      auditCallableExprThisUsage(pw.fnExpr, pw.scope, ctx, unresolved);
      if (pw.keyExpr) {
        const { keys: resolvedKeys, complete } = resolveStaticStringKeysAst(
          pw.keyExpr,
          pw.scope,
          ctx,
        );
        if (
          !complete ||
          resolvedKeys.length === 0 ||
          resolvedKeys.some((k) => IMPLICIT_COERCION_CALLBACK_PROPS.has(k))
        ) {
          auditReturnedCoercionFromCallableExpr(pw.fnExpr, pw.scope, ctx, unresolved);
        }
      }
    }
  } else if (pw.kind === "unknown") {
    if (unresolved) {
      unresolved.push(pw.reason || "unresolved property mutation on define object");
    }
  }
}

function auditDefineSlotContents(slot, ctx, outKeys, visited, unresolved, {
  auditedPropWrites = null,
  auditedAssignCalls = null,
} = {}) {
  for (const val of slot.values) {
    extractKeysFromDefineAst(val.expr, val.scope, ctx, outKeys, visited, unresolved);
  }
  for (const fnDecl of slot.fnDecls) {
    extractKeysFromFunctionBodyAst(
      fnDecl.node,
      fnDecl.bodyScope,
      ctx,
      outKeys,
      visited,
      unresolved,
    );
  }
  for (const pw of slot.propWrites) {
    if (unresolved && auditedPropWrites) {
      if (auditedPropWrites.has(pw)) continue;
      auditedPropWrites.add(pw);
    }
    auditPropWrite(pw, ctx, outKeys, unresolved);
  }
  for (const ac of slot.assignCalls) {
    if (unresolved && auditedAssignCalls) {
      if (auditedAssignCalls.has(ac)) continue;
      auditedAssignCalls.add(ac);
    }
    if (ac.isDefineProperties) {
      for (const src of ac.sources) {
        extractKeysFromDefinePropertiesAst(src, ac.scope, ctx, outKeys, visited, unresolved);
      }
    } else {
      for (const src of ac.sources) {
        extractKeysFromDefineAst(src, ac.scope, ctx, outKeys, visited, unresolved);
      }
    }
  }
}

function extractKeysFromDefineAst(expr, scope, ctx, outKeys, visited = new Set(), unresolved = null) {
  const e = unwrapTsExpr(expr);
  if (!e) return;

  if (tsApi.isArrowFunction(e) || tsApi.isFunctionExpression(e)) {
    const bodyScope =
      e.body && tsApi.isBlock(e.body)
        ? ctx.nodeToScope.get(e.body) ?? scope
        : ctx.nodeToScope.get(e) ?? scope;
    extractKeysFromFunctionBodyAst(e, bodyScope, ctx, outKeys, visited, unresolved, {
      markReturnNodesAsDefineValues: ctx.auditedDefineValueNodes.has(expr) || ctx.auditedDefineValueNodes.has(e),
    });
    return;
  }

  if (tsApi.isConditionalExpression(e)) {
    extractKeysFromDefineAst(e.whenTrue, scope, ctx, outKeys, visited, unresolved);
    extractKeysFromDefineAst(e.whenFalse, scope, ctx, outKeys, visited, unresolved);
    return;
  }

  if (tsApi.isBinaryExpression(e)) {
    const op = e.operatorToken.kind;
    if (
      op === tsApi.SyntaxKind.BarBarToken ||
      op === tsApi.SyntaxKind.QuestionQuestionToken ||
      op === tsApi.SyntaxKind.QuestionQuestionEqualsToken ||
      op === tsApi.SyntaxKind.BarBarEqualsToken ||
      op === tsApi.SyntaxKind.AmpersandAmpersandEqualsToken
    ) {
      extractKeysFromDefineAst(e.left, scope, ctx, outKeys, visited, unresolved);
      extractKeysFromDefineAst(e.right, scope, ctx, outKeys, visited, unresolved);
      return;
    }
    if (
      op === tsApi.SyntaxKind.AmpersandAmpersandToken ||
      op === tsApi.SyntaxKind.CommaToken
    ) {
      extractKeysFromDefineAst(e.right, scope, ctx, outKeys, visited, unresolved);
      return;
    }
    if (op === tsApi.SyntaxKind.EqualsToken) {
      extractKeysFromDefineAst(e.right, scope, ctx, outKeys, visited, unresolved);
      const lhs = unwrapTsExpr(e.left);
      if (lhs && tsApi.isIdentifier(lhs)) {
        const slot = ctx.lookupSlot(scope, lhs.text);
        if (!slot) {
          if (unresolved) {
            unresolved.push(
              `unresolved chained define assignment target "${formatAstSlice(e.left, ctx.sf)}"`,
            );
          }
        } else {
          ctx.resolvedDefineSlots.add(slot);
        }
      } else if (lhs && isDirectDefineAccessExpr(lhs, scope, ctx)) {
        // Direct `.define` target (e.g. `cfg.a.define = cfg.b.define = { ... }`) is modeled.
      } else if (unresolved) {
        unresolved.push(
          `unresolved chained define assignment target "${formatAstSlice(e.left, ctx.sf)}"`,
        );
      }
      return;
    }
  }

  if (
    tsApi.isVoidExpression(e) ||
    e.kind === tsApi.SyntaxKind.NullKeyword ||
    e.kind === tsApi.SyntaxKind.TrueKeyword ||
    e.kind === tsApi.SyntaxKind.FalseKeyword
  ) {
    return;
  }

  if (tsApi.isIdentifier(e)) {
    const name = e.text;
    if (name === "undefined" && !ctx.lookupSlot(scope, "undefined")) return;
    const slot = ctx.lookupSlot(scope, name);
    if (slot) ctx.resolvedDefineSlots.add(slot);
    if (
      !slot ||
      slot.hasUnknownWrite ||
      (slot.values.length === 0 &&
        slot.propWrites.length === 0 &&
        slot.assignCalls.length === 0 &&
        slot.fnDecls.length === 0)
    ) {
      if (unresolved) {
        unresolved.push(`unresolved define identifier "${name}"`);
      }
      return;
    }
    if (visited.has(slot.id)) {
      return;
    }
    const nextVisited = new Set(visited);
    nextVisited.add(slot.id);
    auditDefineSlotContents(slot, ctx, outKeys, nextVisited, unresolved);
    return;
  }

  if (tsApi.isObjectLiteralExpression(e)) {
    ctx.auditedDefineObjectNodes.add(e);
    for (const prop of e.properties) {
      if (tsApi.isSpreadAssignment(prop)) {
        extractKeysFromDefineAst(prop.expression, scope, ctx, outKeys, visited, unresolved);
        continue;
      }
      if (
        tsApi.isPropertyAssignment(prop) ||
        tsApi.isGetAccessorDeclaration(prop) ||
        tsApi.isSetAccessorDeclaration(prop) ||
        tsApi.isMethodDeclaration(prop)
      ) {
        const info = resolvePropertyNameInfoAst(prop.name, scope, ctx);
        for (const k of info.keys) {
          if (T3CODE_DEFINE_KEY_RE.test(k)) outKeys.add(k);
        }
        if ((!info.complete || info.keys.length === 0) && unresolved) {
          unresolved.push(
            `unresolved computed define key [${formatAstSlice(
              tsApi.isComputedPropertyName(prop.name) ? prop.name.expression : prop.name,
              ctx.sf,
            )}]`,
          );
        }
        if (
          tsApi.isGetAccessorDeclaration(prop) ||
          tsApi.isSetAccessorDeclaration(prop) ||
          tsApi.isMethodDeclaration(prop)
        ) {
          auditDefineAccessorThisUsage(prop, ctx, unresolved);
          if (
            tsApi.isGetAccessorDeclaration(prop) &&
            unresolved &&
            (!info.complete ||
              info.keys.length === 0 ||
              info.keys.some((k) => IMPLICIT_COERCION_CALLBACK_PROPS.has(k)))
          ) {
            const ownerScope = ctx.nodeToScope.get(prop) ?? scope;
            const bodyScope =
              prop.body && tsApi.isBlock(prop.body)
                ? ctx.nodeToScope.get(prop.body) ?? ownerScope
                : ownerScope;
            auditFunctionReturnedCallablesThisUsage(prop, bodyScope, ctx, unresolved);
          }
        } else if (tsApi.isPropertyAssignment(prop)) {
          if (info.keys.some((k) => IMPLICIT_COERCION_CALLBACK_PROPS.has(k))) {
            auditCallableExprThisUsage(prop.initializer, scope, ctx, unresolved);
          } else {
            const init = unwrapTsExpr(prop.initializer);
            if (init && tsApi.isFunctionExpression(init)) {
              auditDefineAccessorThisUsage(init, ctx, unresolved);
            }
          }
        }
        continue;
      }
      if (tsApi.isShorthandPropertyAssignment(prop)) {
        if (T3CODE_DEFINE_KEY_RE.test(prop.name.text)) {
          outKeys.add(prop.name.text);
        }
        if (IMPLICIT_COERCION_CALLBACK_PROPS.has(prop.name.text)) {
          auditCallableExprThisUsage(prop.name, scope, ctx, unresolved);
        }
      }
    }
    return;
  }

  if (tsApi.isCallExpression(e)) {
    const callee = unwrapTsExpr(e.expression);
    const match = matchBuiltinMetaMethod(callee, scope, ctx);
    if (match) {
      if (match.mode === "indirect") {
        if (unresolved) {
          unresolved.push(`unresolved indirect define call "${formatAstSlice(e, ctx.sf)}"`);
        }
        return;
      }
      const args = match.argOffset > 0 ? e.arguments.slice(match.argOffset) : e.arguments;
      if (match.root === "Object" && match.method === "assign") {
        if (args.length === 0 || args.some((a) => tsApi.isSpreadElement(a))) {
          if (unresolved) {
            unresolved.push(`unresolved define call "${formatAstSlice(e, ctx.sf)}"`);
          }
          return;
        }
        for (const arg of args) {
          extractKeysFromDefineAst(arg, scope, ctx, outKeys, visited, unresolved);
        }
        return;
      }
      if (match.root === "Object" && match.method === "defineProperty") {
        if (args.length < 3 || args.slice(0, 3).some((a) => tsApi.isSpreadElement(a))) {
          if (unresolved) {
            unresolved.push(`unresolved define call "${formatAstSlice(e, ctx.sf)}"`);
          }
          return;
        }
        extractKeysFromDefineAst(args[0], scope, ctx, outKeys, visited, unresolved);
        auditDefineKeyAndDescriptorWrite(args[1], args[2], scope, ctx, outKeys, unresolved);
        return;
      }
      if (match.root === "Object" && match.method === "defineProperties") {
        if (args.length < 2 || args.slice(0, 2).some((a) => tsApi.isSpreadElement(a))) {
          if (unresolved) {
            unresolved.push(`unresolved define call "${formatAstSlice(e, ctx.sf)}"`);
          }
          return;
        }
        extractKeysFromDefineAst(args[0], scope, ctx, outKeys, visited, unresolved);
        extractKeysFromDefinePropertiesAst(args[1], scope, ctx, outKeys, visited, unresolved);
        return;
      }
      if (match.root === "Object" && match.method === "create") {
        if (args.length === 0 || args.some((a) => tsApi.isSpreadElement(a))) {
          if (unresolved) {
            unresolved.push(`unresolved Object.create define call "${formatAstSlice(e, ctx.sf)}"`);
          }
          return;
        }
        const proto = unwrapCommaAndTsExpr(args[0]);
        if (!proto || proto.kind !== tsApi.SyntaxKind.NullKeyword) {
          if (unresolved) {
            unresolved.push(
              `unresolved non-null prototype in Object.create define call "${formatAstSlice(e, ctx.sf)}"`,
            );
          }
          return;
        }
        if (args.length >= 2) {
          extractKeysFromDefinePropertiesAst(args[1], scope, ctx, outKeys, visited, unresolved);
        }
        return;
      }
      if (unresolved) {
        unresolved.push(`unresolved define call "${formatAstSlice(e, ctx.sf)}"`);
      }
      return;
    }
    if (isReflectApplyCallWithMetaMethod(callee, e, scope, ctx)) {
      if (unresolved) {
        unresolved.push(`unresolved Reflect.apply define call "${formatAstSlice(e, ctx.sf)}"`);
      }
      return;
    }
    if (callee && tsApi.isIdentifier(callee)) {
      const fnName = callee.text;
      const slot = ctx.lookupSlot(scope, fnName);
      if (!slot || slot.hasUnknownWrite || (slot.fnDecls.length === 0 && slot.values.length === 0)) {
        if (unresolved) {
          unresolved.push(`unresolved define call "${formatAstSlice(e, ctx.sf)}"`);
        }
      } else if (!visited.has(slot.id)) {
        const nextVisited = new Set(visited);
        nextVisited.add(slot.id);
        for (const fnDecl of slot.fnDecls) {
          extractKeysFromFunctionBodyAst(
            fnDecl.node,
            fnDecl.bodyScope,
            ctx,
            outKeys,
            nextVisited,
            unresolved,
          );
        }
        for (const val of slot.values) {
          extractKeysFromDefineAst(val.expr, val.scope, ctx, outKeys, nextVisited, unresolved);
        }
      }
      for (const arg of e.arguments) {
        extractKeysFromDefineAst(arg, scope, ctx, outKeys, visited, null);
      }
      return;
    }
    if (unresolved) {
      unresolved.push(`unresolved define call "${formatAstSlice(e, ctx.sf)}"`);
    }
    return;
  }

  if (unresolved) {
    unresolved.push(`unresolved define expression "${formatAstSlice(e, ctx.sf)}"`);
  }
}

function exprResolvesToClassNode(expr, scope, ctx, targetClsNode, visited = new Set()) {
  const e = unwrapCommaAndTsExpr(expr);
  if (!e) return false;
  if (e === targetClsNode) return true;
  if (tsApi.isConditionalExpression(e)) {
    return (
      exprResolvesToClassNode(e.whenTrue, scope, ctx, targetClsNode, visited) ||
      exprResolvesToClassNode(e.whenFalse, scope, ctx, targetClsNode, visited)
    );
  }
  if (tsApi.isBinaryExpression(e)) {
    const op = e.operatorToken.kind;
    if (op === tsApi.SyntaxKind.BarBarToken || op === tsApi.SyntaxKind.QuestionQuestionToken) {
      return (
        exprResolvesToClassNode(e.left, scope, ctx, targetClsNode, visited) ||
        exprResolvesToClassNode(e.right, scope, ctx, targetClsNode, visited)
      );
    }
    if (op === tsApi.SyntaxKind.AmpersandAmpersandToken) {
      return exprResolvesToClassNode(e.right, scope, ctx, targetClsNode, visited);
    }
  }
  if (tsApi.isIdentifier(e)) {
    const slot = ctx.lookupSlot(scope, e.text);
    if (!slot || visited.has(slot.id)) return false;
    if (slot.classDecls.includes(targetClsNode)) return true;
    const nextVisited = new Set(visited);
    nextVisited.add(slot.id);
    return slot.values.some((v) =>
      exprResolvesToClassNode(v.expr, v.scope, ctx, targetClsNode, nextVisited),
    );
  }
  return false;
}

function exprContainsDirectDefineRead(expr, scope, ctx) {
  const e = unwrapTsExpr(expr);
  if (!e) return false;
  if (isDirectDefineAccessExpr(e, scope, ctx)) return true;
  if (tsApi.isConditionalExpression(e)) {
    return (
      exprContainsDirectDefineRead(e.whenTrue, scope, ctx) ||
      exprContainsDirectDefineRead(e.whenFalse, scope, ctx)
    );
  }
  if (tsApi.isBinaryExpression(e)) {
    const op = e.operatorToken.kind;
    if (
      isSupportedWriteAssignOp(op) ||
      op === tsApi.SyntaxKind.BarBarToken ||
      op === tsApi.SyntaxKind.QuestionQuestionToken
    ) {
      return (
        exprContainsDirectDefineRead(e.left, scope, ctx) ||
        exprContainsDirectDefineRead(e.right, scope, ctx)
      );
    }
    if (
      op === tsApi.SyntaxKind.AmpersandAmpersandToken ||
      op === tsApi.SyntaxKind.CommaToken
    ) {
      return exprContainsDirectDefineRead(e.right, scope, ctx);
    }
  }
  if (tsApi.isCallExpression(e)) {
    const match = matchBuiltinMetaMethod(unwrapTsExpr(e.expression), scope, ctx);
    if (
      match &&
      (match.mode === "direct" || match.mode === "call") &&
      match.root === "Object" &&
      (match.method === "assign" ||
        match.method === "defineProperty" ||
        match.method === "defineProperties")
    ) {
      const args = match.argOffset > 0 ? e.arguments.slice(match.argOffset) : e.arguments;
      if (args.length >= 1 && !tsApi.isSpreadElement(args[0])) {
        return exprContainsDirectDefineRead(args[0], scope, ctx);
      }
    }
  }
  return false;
}

function exprCanAliasDefineSlot(expr, scope, ctx, defineReachableSlots) {
  const e = unwrapTsExpr(expr);
  if (!e) return false;
  if (tsApi.isIdentifier(e)) {
    const slot = ctx.lookupSlot(scope, e.text);
    return Boolean(slot && defineReachableSlots.has(slot));
  }
  if (tsApi.isConditionalExpression(e)) {
    return (
      exprCanAliasDefineSlot(e.whenTrue, scope, ctx, defineReachableSlots) ||
      exprCanAliasDefineSlot(e.whenFalse, scope, ctx, defineReachableSlots)
    );
  }
  if (tsApi.isBinaryExpression(e)) {
    const op = e.operatorToken.kind;
    if (
      op === tsApi.SyntaxKind.BarBarToken ||
      op === tsApi.SyntaxKind.QuestionQuestionToken ||
      op === tsApi.SyntaxKind.QuestionQuestionEqualsToken ||
      op === tsApi.SyntaxKind.BarBarEqualsToken ||
      op === tsApi.SyntaxKind.AmpersandAmpersandEqualsToken
    ) {
      return (
        exprCanAliasDefineSlot(e.left, scope, ctx, defineReachableSlots) ||
        exprCanAliasDefineSlot(e.right, scope, ctx, defineReachableSlots)
      );
    }
    if (op === tsApi.SyntaxKind.EqualsToken) {
      return (
        exprCanAliasDefineSlot(e.left, scope, ctx, defineReachableSlots) ||
        exprCanAliasDefineSlot(e.right, scope, ctx, defineReachableSlots)
      );
    }
    if (
      op === tsApi.SyntaxKind.AmpersandAmpersandToken ||
      op === tsApi.SyntaxKind.CommaToken
    ) {
      return exprCanAliasDefineSlot(e.right, scope, ctx, defineReachableSlots);
    }
  }
  if (tsApi.isCallExpression(e)) {
    const match = matchBuiltinMetaMethod(unwrapTsExpr(e.expression), scope, ctx);
    if (
      match &&
      (match.mode === "direct" || match.mode === "call") &&
      match.root === "Object" &&
      (match.method === "assign" ||
        match.method === "defineProperty" ||
        match.method === "defineProperties")
    ) {
      const args = match.argOffset > 0 ? e.arguments.slice(match.argOffset) : e.arguments;
      if (args.length >= 1 && !tsApi.isSpreadElement(args[0])) {
        return exprCanAliasDefineSlot(args[0], scope, ctx, defineReachableSlots);
      }
    }
  }
  return false;
}

const IMPLICIT_COERCION_CALLBACK_PROPS = new Set(["valueOf", "toString", "toJSON"]);

const DISALLOWED_DEFINE_READ_PROPS = new Set([
  "__defineGetter__",
  "__defineSetter__",
  "__proto__",
  "constructor",
  "valueOf",
  "toString",
  "hasOwnProperty",
]);

function isNonValueIdentifierPosition(node) {
  const p = node.parent;
  if (!p) return true;
  if (tsApi.isVariableDeclaration(p) && p.name === node) return true;
  if (tsApi.isParameter(p) && p.name === node) return true;
  if (
    (tsApi.isFunctionDeclaration(p) ||
      tsApi.isFunctionExpression(p) ||
      tsApi.isClassDeclaration(p) ||
      tsApi.isClassExpression(p) ||
      tsApi.isMethodDeclaration(p) ||
      tsApi.isGetAccessorDeclaration(p) ||
      tsApi.isSetAccessorDeclaration(p) ||
      tsApi.isPropertyDeclaration(p) ||
      tsApi.isEnumDeclaration(p) ||
      tsApi.isEnumMember(p) ||
      tsApi.isModuleDeclaration(p)) &&
    p.name === node
  ) {
    return true;
  }
  if (tsApi.isBindingElement(p) && (p.name === node || p.propertyName === node)) return true;
  if (tsApi.isPropertyAccessExpression(p) && p.name === node) return true;
  if (tsApi.isPropertyAssignment(p) && p.name === node) return true;
  if (tsApi.isLabeledStatement(p) && p.label === node) return true;
  if (tsApi.isBreakOrContinueStatement(p) && p.label === node) return true;
  if (tsApi.isMetaProperty(p)) return true;
  if (tsApi.isShorthandPropertyAssignment(p) && p.name === node) {
    return Boolean(p.parent && isAssignmentTargetPattern(p.parent));
  }
  if (isDestructuringOrDiscardedAssignLhs(node)) return true;
  return false;
}

function isInsideDestructuringTarget(node) {
  let cur = node;
  let sawPattern = false;
  while (cur && cur.parent) {
    const p = cur.parent;
    if (
      tsApi.isParenthesizedExpression(p) ||
      tsApi.isAsExpression(p) ||
      tsApi.isSatisfiesExpression(p) ||
      tsApi.isTypeAssertionExpression(p) ||
      tsApi.isNonNullExpression(p)
    ) {
      cur = p;
      continue;
    }
    if (
      tsApi.isBinaryExpression(p) &&
      p.operatorToken.kind === tsApi.SyntaxKind.EqualsToken &&
      unwrapTsExpr(p.left) === unwrapTsExpr(cur)
    ) {
      if (sawPattern) return true;
      cur = p;
      continue;
    }
    if (tsApi.isForOfStatement(p) || tsApi.isForInStatement(p)) {
      return unwrapTsExpr(p.initializer) === unwrapTsExpr(cur);
    }
    if (tsApi.isPropertyAssignment(p) && p.initializer === cur && p.parent) {
      sawPattern = true;
      cur = p.parent;
      continue;
    }
    if (
      (tsApi.isSpreadAssignment(p) || tsApi.isSpreadElement(p)) &&
      p.expression === cur &&
      p.parent
    ) {
      sawPattern = true;
      cur = p.parent;
      continue;
    }
    if (tsApi.isArrayLiteralExpression(p)) {
      sawPattern = true;
      cur = p;
      continue;
    }
    break;
  }
  return false;
}

function isDirectDiscardedEqualsLhs(node) {
  let cur = node;
  while (cur && cur.parent) {
    const p = cur.parent;
    if (
      tsApi.isParenthesizedExpression(p) ||
      tsApi.isAsExpression(p) ||
      tsApi.isSatisfiesExpression(p) ||
      tsApi.isTypeAssertionExpression(p) ||
      tsApi.isNonNullExpression(p)
    ) {
      cur = p;
      continue;
    }
    if (
      tsApi.isBinaryExpression(p) &&
      p.operatorToken.kind === tsApi.SyntaxKind.EqualsToken &&
      p.left === cur
    ) {
      return isDiscardedExprResult(p);
    }
    return false;
  }
  return false;
}

function isDestructuringOrDiscardedAssignLhs(node) {
  return isInsideDestructuringTarget(node) || isDirectDiscardedEqualsLhs(node);
}

function subtreeTouchesDefineReachable(node, ctx, defineReachableSlots) {
  let touched = false;
  function walk(cur) {
    if (!cur || touched || isSkippableRuntimeNode(cur)) return;
    const scope = ctx.nodeToScope.get(cur) ?? ctx.rootScope;
    if (tsApi.isIdentifier(cur) && !isNonValueIdentifierPosition(cur)) {
      const slot = ctx.lookupSlot(scope, cur.text);
      if (slot && defineReachableSlots.has(slot)) {
        touched = true;
        return;
      }
    }
    if (isDirectDefineAccessExpr(cur, scope, ctx)) {
      touched = true;
      return;
    }
    forEachRuntimeChild(cur, walk);
  }
  walk(node);
  return touched;
}

function exprHasIncompleteNonNumericElementAccess(expr, scope, ctx) {
  const e = unwrapTsExpr(expr);
  if (!e) return false;
  if (tsApi.isElementAccessExpression(e)) {
    if (e.argumentExpression && !isNumericIndexExpr(e.argumentExpression)) {
      const res = resolveStaticStringKeysAst(e.argumentExpression, scope, ctx);
      if (
        (!res.complete || res.keys.length === 0) &&
        !isUnshadowedProcessEnv(e.expression, scope, ctx)
      ) {
        return true;
      }
    }
    return exprHasIncompleteNonNumericElementAccess(e.expression, scope, ctx);
  }
  if (tsApi.isPropertyAccessExpression(e)) {
    return exprHasIncompleteNonNumericElementAccess(e.expression, scope, ctx);
  }
  if (tsApi.isConditionalExpression(e)) {
    return (
      exprHasIncompleteNonNumericElementAccess(e.whenTrue, scope, ctx) ||
      exprHasIncompleteNonNumericElementAccess(e.whenFalse, scope, ctx)
    );
  }
  if (tsApi.isBinaryExpression(e)) {
    const op = e.operatorToken.kind;
    if (
      op === tsApi.SyntaxKind.BarBarToken ||
      op === tsApi.SyntaxKind.QuestionQuestionToken ||
      op === tsApi.SyntaxKind.QuestionQuestionEqualsToken ||
      op === tsApi.SyntaxKind.BarBarEqualsToken ||
      op === tsApi.SyntaxKind.AmpersandAmpersandEqualsToken
    ) {
      return (
        exprHasIncompleteNonNumericElementAccess(e.left, scope, ctx) ||
        exprHasIncompleteNonNumericElementAccess(e.right, scope, ctx)
      );
    }
    if (
      op === tsApi.SyntaxKind.EqualsToken ||
      op === tsApi.SyntaxKind.AmpersandAmpersandToken ||
      op === tsApi.SyntaxKind.CommaToken
    ) {
      return exprHasIncompleteNonNumericElementAccess(e.right, scope, ctx);
    }
  }
  return false;
}

function getListItemAt(list, targetIdx) {
  if (!list || targetIdx < 0) return undefined;
  let idx = 0;
  for (const item of list) {
    if (idx === targetIdx) return item;
    idx += 1;
  }
  return undefined;
}

function collectSuperCallsInConstructor(ctorNode, ctx) {
  const calls = [];
  if (!ctorNode) return calls;
  function walk(node) {
    if (!node || isSkippableRuntimeNode(node)) return;
    if (tsApi.isCallExpression(node) && node.expression.kind === tsApi.SyntaxKind.SuperKeyword) {
      calls.push({ node, scope: ctx.nodeToScope.get(node) ?? ctx.rootScope });
    }
    forEachOuterThisChild(node, ctorNode, walk);
  }
  for (const param of ctorNode.parameters ?? []) {
    walk(param);
  }
  if (ctorNode.body) walk(ctorNode.body);
  return calls;
}

function auditTrackedClassStaticThisUses(info, ctx, outKeys, unresolved) {
  const clsNode = info.clsNode;
  if (!clsNode || !clsNode.members || info.exposedParamIndices.size === 0) return;

  function subtreeContainsUnboundThis(root) {
    let found = false;
    function scan(node) {
      if (!node || found || isSkippableRuntimeNode(node)) return;
      if (node.kind === tsApi.SyntaxKind.ThisKeyword) {
        found = true;
        return;
      }
      forEachOuterThisChild(node, root, scan);
    }
    scan(root);
    return found;
  }

  function isSafeStaticThisUse(thisNode) {
    let cur = thisNode;
    while (
      cur.parent &&
      (tsApi.isParenthesizedExpression(cur.parent) ||
        tsApi.isAsExpression(cur.parent) ||
        tsApi.isSatisfiesExpression(cur.parent) ||
        tsApi.isTypeAssertionExpression(cur.parent) ||
        tsApi.isNonNullExpression(cur.parent))
    ) {
      cur = cur.parent;
    }
    const p = cur.parent;
    if (!p) return false;
    if (tsApi.isNewExpression(p) && p.expression === cur) return true;
    if (
      (tsApi.isPropertyAccessExpression(p) || tsApi.isElementAccessExpression(p)) &&
      p.expression === cur
    ) {
      return true;
    }
    return false;
  }

  function walkStaticRoot(root) {
    if (!root) return;
    function walk(node) {
      if (!node || isSkippableRuntimeNode(node)) return;
      const scope = ctx.nodeToScope.get(node) ?? info.innerScope;

      if (tsApi.isNewExpression(node)) {
        const targetExpr = unwrapTsExpr(node.expression);
        if (targetExpr && targetExpr.kind === tsApi.SyntaxKind.ThisKeyword) {
          const newArgs = node.arguments ?? [];
          for (const paramIdx of info.exposedParamIndices) {
            const hasSpreadBeforeOrAt =
              paramIdx >= 0 &&
              newArgs.some((arg, idx) => idx <= paramIdx && tsApi.isSpreadElement(arg));
            if (hasSpreadBeforeOrAt) {
              unresolved.push(
                `unresolved spread argument in static new this(...) "${formatAstSlice(node, ctx.sf)}"`,
              );
            } else {
              const arg = getListItemAt(newArgs, paramIdx);
              if (arg) {
                ctx.auditedDefineValueNodes.add(arg);
                extractKeysFromDefineAst(arg, scope, ctx, outKeys, new Set(), unresolved);
              }
            }
          }
        }
      } else if (tsApi.isCallExpression(node)) {
        const callee = unwrapCommaAndTsExpr(node.expression);
        const match = matchBuiltinMetaMethod(callee, scope, ctx);
        if (match && match.root === "Reflect" && match.method === "construct") {
          const args = match.argOffset > 0 ? node.arguments.slice(match.argOffset) : node.arguments;
          if (match.mode === "indirect" || args.some((a) => subtreeContainsUnboundThis(a))) {
            unresolved.push(
              `unresolved Reflect.construct(this, ...) in static member "${formatAstSlice(node, ctx.sf)}"`,
            );
          }
        } else if (
          isReflectApplyCallWithMetaMethod(callee, node, scope, ctx) &&
          node.arguments.some((a) => subtreeContainsUnboundThis(a))
        ) {
          unresolved.push(
            `unresolved Reflect.apply construct with this in static member "${formatAstSlice(node, ctx.sf)}"`,
          );
        }
      } else if (node.kind === tsApi.SyntaxKind.ThisKeyword) {
        if (!isSafeStaticThisUse(node)) {
          unresolved.push(
            `define-param class "this" escapes in static member "${formatAstSlice(node.parent ?? node, ctx.sf)}"`,
          );
        }
      }

      forEachOuterThisChild(node, root, walk);
    }
    walk(root);
  }

  for (const member of clsNode.members) {
    if (tsApi.isClassStaticBlockDeclaration(member)) {
      walkStaticRoot(member.body);
      continue;
    }
    if (!hasStaticModifier(member)) continue;
    if (
      (tsApi.isMethodDeclaration(member) ||
        tsApi.isGetAccessorDeclaration(member) ||
        tsApi.isSetAccessorDeclaration(member)) &&
      member.body
    ) {
      for (const param of member.parameters ?? []) {
        walkStaticRoot(param);
      }
      walkStaticRoot(member.body);
    } else if (
      tsApi.isPropertyDeclaration(member) &&
      !hasDeclareModifier(member) &&
      member.initializer
    ) {
      walkStaticRoot(member.initializer);
    }
  }
}

function auditTrackedDefineParamPropClasses(ctx, outKeys, unresolved) {
  const trackedClasses = ctx.trackedDefineClasses;

  for (const entry of ctx.classNodes) {
    const clsNode = entry.node;
    const ownCtor =
      clsNode.members.find((m) => tsApi.isConstructorDeclaration(m) && Boolean(m.body)) ?? null;
    if (!ownCtor) continue;
    let idx = 0;
    for (const param of ownCtor.parameters) {
      if (
        hasParamPropertyModifier(param) &&
        tsApi.isIdentifier(param.name) &&
        param.name.text === "define"
      ) {
        let info = trackedClasses.get(clsNode);
        if (!info) {
          info = {
            clsNode,
            enclosingScope: entry.enclosingScope,
            innerScope: entry.innerScope,
            ownCtor,
            exposedParamIndices: new Set(),
            superParamIndices: new Set(),
          };
          trackedClasses.set(clsNode, info);
        }
        info.exposedParamIndices.add(idx);
      }
      idx += 1;
    }
  }

  let clsChanged = true;
  while (clsChanged) {
    clsChanged = false;
    for (const entry of ctx.classNodes) {
      const clsNode = entry.node;
      const extClause = clsNode.heritageClauses?.find(
        (hc) => hc.token === tsApi.SyntaxKind.ExtendsKeyword,
      );
      if (!extClause || !extClause.types) continue;
      const ownCtor =
        clsNode.members.find((m) => tsApi.isConstructorDeclaration(m) && Boolean(m.body)) ?? null;

      for (const typeNode of extClause.types) {
        if (!typeNode.expression) continue;
        for (const [baseNode, baseInfo] of trackedClasses) {
          if (baseInfo.exposedParamIndices.size === 0) continue;
          if (!exprResolvesToClassNode(typeNode.expression, entry.enclosingScope, ctx, baseNode)) {
            continue;
          }
          let subInfo = trackedClasses.get(clsNode);
          if (!subInfo) {
            subInfo = {
              clsNode,
              enclosingScope: entry.enclosingScope,
              innerScope: entry.innerScope,
              ownCtor,
              exposedParamIndices: new Set(),
              superParamIndices: new Set(),
            };
            trackedClasses.set(clsNode, subInfo);
            clsChanged = true;
          }
          for (const paramIdx of baseInfo.exposedParamIndices) {
            if (!ownCtor) {
              if (!subInfo.exposedParamIndices.has(paramIdx)) {
                subInfo.exposedParamIndices.add(paramIdx);
                clsChanged = true;
              }
            } else if (!subInfo.superParamIndices.has(paramIdx)) {
              subInfo.superParamIndices.add(paramIdx);
              clsChanged = true;
            }
          }
        }
      }
    }
  }

  for (const info of trackedClasses.values()) {
    for (const paramIdx of info.exposedParamIndices) {
      for (const { node: newExpr, scope: newScope } of ctx.newExpressions) {
        if (exprResolvesToClassNode(newExpr.expression, newScope, ctx, info.clsNode)) {
          const newArgs = newExpr.arguments ?? [];
          const hasSpreadBeforeOrAt =
            paramIdx >= 0 &&
            newArgs.some((arg, idx) => idx <= paramIdx && tsApi.isSpreadElement(arg));
          if (hasSpreadBeforeOrAt) {
            unresolved.push(
              `unresolved spread argument in constructor instantiation "${formatAstSlice(newExpr, ctx.sf)}"`,
            );
          } else {
            const arg = getListItemAt(newArgs, paramIdx);
            if (arg) {
              ctx.auditedDefineValueNodes.add(arg);
              extractKeysFromDefineAst(arg, newScope, ctx, outKeys, new Set(), unresolved);
            }
          }
        }
      }
    }

    if (info.ownCtor && info.superParamIndices.size > 0) {
      let ownDefineParamSlot = null;
      const ctorScope = ctx.nodeToScope.get(info.ownCtor) ?? info.enclosingScope;
      const candidateSlot = ctx.lookupSlot(ctorScope, "define");
      if (
        candidateSlot &&
        ctx.paramPropDefineSlots.has(candidateSlot) &&
        candidateSlot.declFnOwner === info.ownCtor
      ) {
        ownDefineParamSlot = candidateSlot;
      }

      const superCalls = collectSuperCallsInConstructor(info.ownCtor, ctx);
      for (const { node: callNode, scope: callScope } of superCalls) {
        const args = callNode.arguments ?? [];
        for (const baseParamIdx of info.superParamIndices) {
          const hasSpreadBeforeOrAt =
            baseParamIdx >= 0 &&
            args.some((arg, idx) => idx <= baseParamIdx && tsApi.isSpreadElement(arg));
          if (hasSpreadBeforeOrAt) {
            unresolved.push(
              `unresolved spread argument in super() call "${formatAstSlice(callNode, ctx.sf)}"`,
            );
          } else {
            const arg = getListItemAt(args, baseParamIdx);
            if (arg) {
              const unwrappedArg = unwrapTsExpr(arg);
              const argSlot =
                unwrappedArg && tsApi.isIdentifier(unwrappedArg)
                  ? ctx.lookupSlot(callScope, unwrappedArg.text)
                  : null;
              if (
                argSlot &&
                ownDefineParamSlot &&
                argSlot === ownDefineParamSlot &&
                argSlot.values.length === 0 &&
                !argSlot.hasNonDestructuredDefineUnknownWrite
              ) {
                ctx.superDefinePassthroughArgs.add(arg);
                ctx.superDefinePassthroughArgs.add(unwrappedArg);
              } else {
                ctx.auditedDefineValueNodes.add(arg);
                extractKeysFromDefineAst(arg, callScope, ctx, outKeys, new Set(), unresolved);
              }
            }
          }
        }
      }
    }

    auditTrackedClassStaticThisUses(info, ctx, outKeys, unresolved);
  }
}

const SAFE_FS_STRING_ENCODINGS = new Set([
  "utf8",
  "utf-8",
  "ascii",
  "latin1",
  "binary",
  "base64",
  "base64url",
  "hex",
  "utf16le",
  "ucs2",
  "ucs-2",
]);

const SAFE_FS_READONLY_FLAGS = new Set(["r", "rs", "sr"]);

const SAFE_NODE_PATH_STRING_METHODS = new Set([
  "join",
  "resolve",
  "relative",
  "dirname",
  "basename",
  "extname",
  "normalize",
]);

const SAFE_FROM_ENTRIES_STRING_METHODS = new Set([
  "replace",
  "replaceAll",
  "trim",
  "trimStart",
  "trimEnd",
  "toLowerCase",
  "toUpperCase",
  "slice",
  "substring",
]);

const FORBIDDEN_NODE_MODULE_MEMBERS = new Set(["default", "posix", "win32"]);

function isConstVarDeclNode(varDecl) {
  if (!varDecl || !tsApi.isVariableDeclaration(varDecl)) return false;
  const list = varDecl.parent;
  if (!list || !tsApi.isVariableDeclarationList(list)) return false;
  return (list.flags & tsApi.NodeFlags.Const) !== 0;
}

function normalizeSafeNodeModuleForFromEntries(spec) {
  if (typeof spec !== "string") return null;
  if (spec === "node:fs") return "node:fs";
  if (spec === "node:path") return "node:path";
  if (spec === "node:url") return "node:url";
  return null;
}

function mapAnyNodeModuleForTaint(spec) {
  if (typeof spec !== "string") return null;
  if (spec === "node:fs" || spec === "fs") return "node:fs";
  if (
    spec === "node:path" ||
    spec === "path" ||
    spec === "node:path/posix" ||
    spec === "path/posix" ||
    spec === "node:path/win32" ||
    spec === "path/win32"
  ) {
    return "node:path";
  }
  if (spec === "node:url" || spec === "url") return "node:url";
  return null;
}

const ALLOWED_PLAIN_IMPORT_META_PROPS = new Set([
  "dirname",
  "filename",
  "url",
  "env",
  "main",
  "hot",
]);

function isWriteTargetNode(node) {
  const cur = unwrapTransparentWrappersUp(node);
  const p = cur?.parent;
  if (!p) return false;
  const unwrappedCur = unwrapTsExpr(cur);
  if (
    tsApi.isBinaryExpression(p) &&
    unwrapTsExpr(p.left) === unwrappedCur &&
    (isSupportedWriteAssignOp(p.operatorToken.kind) || isAnyCompoundAssignOp(p.operatorToken.kind))
  ) {
    return true;
  }
  if (
    (tsApi.isPrefixUnaryExpression(p) || tsApi.isPostfixUnaryExpression(p)) &&
    (p.operator === tsApi.SyntaxKind.PlusPlusToken ||
      p.operator === tsApi.SyntaxKind.MinusMinusToken)
  ) {
    return true;
  }
  if (tsApi.isDeleteExpression(p)) return true;
  if (
    (tsApi.isForOfStatement(p) || tsApi.isForInStatement(p)) &&
    unwrapTsExpr(p.initializer) === unwrappedCur
  ) {
    return true;
  }
  if (isInsideDestructuringTarget(cur)) return true;
  return false;
}

function hasOnlyPlainImportMetaReads(ctx) {
  if (ctx.hasOnlyPlainImportMetaReadsCache !== null) {
    return ctx.hasOnlyPlainImportMetaReadsCache;
  }
  let ok = true;
  function walk(node) {
    if (!node || !ok || isSkippableRuntimeNode(node)) return;
    if (tsApi.isMetaProperty(node) && node.keywordToken === tsApi.SyntaxKind.ImportKeyword) {
      const cur = unwrapTransparentWrappersUp(node);
      const p = cur.parent;
      if (
        !p ||
        !tsApi.isPropertyAccessExpression(p) ||
        p.expression !== cur ||
        !tsApi.isIdentifier(p.name) ||
        !ALLOWED_PLAIN_IMPORT_META_PROPS.has(p.name.text)
      ) {
        ok = false;
        return;
      }
      const propCur = unwrapTransparentWrappersUp(p);
      if (isWriteTargetNode(propCur)) {
        ok = false;
        return;
      }
      let callCheckCur = propCur;
      while (callCheckCur && callCheckCur.parent) {
        const pp = callCheckCur.parent;
        if (
          (tsApi.isCallExpression(pp) && pp.expression === callCheckCur) ||
          (tsApi.isNewExpression(pp) && pp.expression === callCheckCur) ||
          (tsApi.isTaggedTemplateExpression(pp) && pp.tag === callCheckCur)
        ) {
          ok = false;
          return;
        }
        if (
          tsApi.isParenthesizedExpression(pp) ||
          tsApi.isAsExpression(pp) ||
          tsApi.isSatisfiesExpression(pp) ||
          tsApi.isTypeAssertionExpression(pp) ||
          tsApi.isNonNullExpression(pp)
        ) {
          callCheckCur = pp;
          continue;
        }
        if (
          tsApi.isConditionalExpression(pp) &&
          (pp.whenTrue === callCheckCur || pp.whenFalse === callCheckCur)
        ) {
          callCheckCur = pp;
          continue;
        }
        if (tsApi.isBinaryExpression(pp)) {
          const op = pp.operatorToken.kind;
          if (
            op === tsApi.SyntaxKind.AmpersandAmpersandToken ||
            op === tsApi.SyntaxKind.BarBarToken ||
            op === tsApi.SyntaxKind.QuestionQuestionToken
          ) {
            callCheckCur = pp;
            continue;
          }
          if (
            (op === tsApi.SyntaxKind.CommaToken ||
              op === tsApi.SyntaxKind.EqualsToken ||
              op === tsApi.SyntaxKind.QuestionQuestionEqualsToken ||
              op === tsApi.SyntaxKind.BarBarEqualsToken ||
              op === tsApi.SyntaxKind.AmpersandAmpersandEqualsToken) &&
            pp.right === callCheckCur
          ) {
            callCheckCur = pp;
            continue;
          }
        }
        break;
      }
    }
    forEachRuntimeChild(node, walk);
  }
  walk(ctx.sf);
  ctx.hasOnlyPlainImportMetaReadsCache = ok;
  return ok;
}

function hasAsyncModifier(node) {
  if (!node || !tsApi.canHaveModifiers(node)) return false;
  const mods = tsApi.getModifiers(node);
  return Boolean(mods && mods.some((m) => m.kind === tsApi.SyntaxKind.AsyncKeyword));
}

function isPurePrimitiveEntriesArg0(arg0, argScope, ctx, { allSlotRefs, exportedSlotSet, defineReachableSlots }) {
  function isUnexportedConstDecl(varDecl) {
    if (!isConstVarDeclNode(varDecl)) return false;
    const stmt = varDecl.parent?.parent;
    return !(stmt && tsApi.isVariableStatement(stmt) && hasExportModifier(stmt));
  }

  function isCleanLocalConstValueSlot(slot) {
    if (!slot) return false;
    if (
      slot.isParam ||
      slot.isImported ||
      slot.isExportedDecl ||
      exportedSlotSet.has(slot) ||
      slot.hasUnknownWrite ||
      slot.hasUnknownOriginWrite ||
      slot.hasUninitializedOrHoistedDecl ||
      slot.fnDecls.length > 0 ||
      slot.classDecls.length > 0 ||
      slot.propWrites.length > 0 ||
      slot.assignCalls.length > 0 ||
      slot.values.length !== 1 ||
      slot.destructuredBindings.length > 0 ||
      defineReachableSlots.has(slot)
    ) {
      return false;
    }
    const vNode = slot.values[0].node;
    return Boolean(vNode && tsApi.isIdentifier(vNode.name) && isUnexportedConstDecl(vNode));
  }

  function isSingleUseUnescapedConstSlot(slot, refNode) {
    if (!isCleanLocalConstValueSlot(slot)) return false;
    const refs = allSlotRefs.get(slot) ?? [];
    return refs.length === 1 && refs[0] === refNode;
  }

  function isSafeNamespaceSlotNotTouchingMutableExports(slot, visited = new Set()) {
    if (!slot || visited.has(slot.id)) return false;
    if (
      slot.isExportedDecl ||
      exportedSlotSet.has(slot) ||
      slot.propWrites.length > 0 ||
      slot.assignCalls.length > 0 ||
      slot.fnDecls.length > 0 ||
      slot.classDecls.length > 0 ||
      (slot.isImported
        ? slot.values.length > 0 || slot.destructuredBindings.length > 0
        : !isCleanLocalConstValueSlot(slot))
    ) {
      return false;
    }
    const nextVisited = new Set(visited);
    nextVisited.add(slot.id);
    const refs = allSlotRefs.get(slot) ?? [];
    for (const ref of refs) {
      const cur = unwrapTransparentWrappersUp(ref);
      const p = cur.parent;
      if (!p) return false;
      if (tsApi.isPropertyAccessExpression(p) && p.expression === cur) {
        if (!tsApi.isIdentifier(p.name)) return false;
        if (FORBIDDEN_NODE_MODULE_MEMBERS.has(p.name.text)) return false;
        const propCur = unwrapTransparentWrappersUp(p);
        if (isWriteTargetNode(propCur)) return false;
        continue;
      }
      if (tsApi.isVariableDeclaration(p) && p.initializer === cur && isUnexportedConstDecl(p)) {
        if (tsApi.isObjectBindingPattern(p.name)) {
          for (const el of p.name.elements) {
            if (!tsApi.isBindingElement(el) || el.dotDotDotToken) return false;
            const propNameNode = el.propertyName ?? el.name;
            const elScope = ctx.nodeToScope.get(el) ?? ctx.rootScope;
            const info = resolvePropertyNameInfoAst(propNameNode, elScope, ctx);
            if (
              !info.complete ||
              info.keys.length !== 1 ||
              FORBIDDEN_NODE_MODULE_MEMBERS.has(info.keys[0])
            ) {
              return false;
            }
          }
          continue;
        }
        if (tsApi.isIdentifier(p.name)) {
          const aliasScope = ctx.nodeToScope.get(p) ?? ctx.rootScope;
          const aliasSlot = ctx.lookupSlot(aliasScope, p.name.text);
          if (
            !isCleanLocalConstValueSlot(aliasSlot) ||
            !isSafeNamespaceSlotNotTouchingMutableExports(aliasSlot, nextVisited)
          ) {
            return false;
          }
          continue;
        }
      }
      return false;
    }
    return true;
  }

  const taintedNodeModules = new Set();
  for (const s of ctx.allSlots) {
    if (!s.isImported) continue;
    const mod = mapAnyNodeModuleForTaint(s.importSource);
    if (!mod) continue;
    if (
      s.importSource !== mod ||
      s.importedName === "default" ||
      FORBIDDEN_NODE_MODULE_MEMBERS.has(s.importedName)
    ) {
      taintedNodeModules.add(mod);
      continue;
    }
    if (s.importedName === "*") {
      if (!isSafeNamespaceSlotNotTouchingMutableExports(s)) {
        taintedNodeModules.add(mod);
      }
    }
  }

  function resolveSafeNodeModuleMember(expr, scope, visited = new Set()) {
    const e = unwrapTsExpr(expr);
    if (!e) return null;

    if (tsApi.isIdentifier(e)) {
      const slot = ctx.lookupSlot(scope, e.text);
      if (!slot || visited.has(slot.id)) return null;
      const nextVisited = new Set(visited);
      nextVisited.add(slot.id);

      if (slot.isImported) {
        const mod = normalizeSafeNodeModuleForFromEntries(slot.importSource);
        if (!mod || taintedNodeModules.has(mod)) return null;
        if (
          slot.propWrites.length > 0 ||
          slot.assignCalls.length > 0 ||
          slot.values.length > 0 ||
          slot.fnDecls.length > 0 ||
          slot.classDecls.length > 0
        ) {
          return null;
        }
        if (slot.importedName === "*") {
          return { module: mod, member: null };
        }
        if (
          typeof slot.importedName === "string" &&
          slot.importedName.length > 0 &&
          !FORBIDDEN_NODE_MODULE_MEMBERS.has(slot.importedName)
        ) {
          return { module: mod, member: slot.importedName };
        }
        return null;
      }

      if (isCleanLocalConstValueSlot(slot)) {
        return resolveSafeNodeModuleMember(slot.values[0].expr, slot.values[0].scope, nextVisited);
      }

      if (
        slot.values.length === 0 &&
        slot.destructuredBindings.length === 1 &&
        slot.destructuredBindings[0].isVarDecl &&
        !slot.hasUnknownOriginWrite &&
        !slot.hasUninitializedOrHoistedDecl &&
        !slot.isParam &&
        !slot.isExportedDecl &&
        !exportedSlotSet.has(slot) &&
        slot.fnDecls.length === 0 &&
        slot.classDecls.length === 0 &&
        slot.propWrites.length === 0 &&
        slot.assignCalls.length === 0
      ) {
        const db = slot.destructuredBindings[0];
        let baseInfo = resolveSafeNodeModuleMember(db.baseExpr, db.scope, nextVisited);
        if (!baseInfo) return null;
        for (const pNode of db.pathNodes) {
          const pInfo = resolvePropertyNameInfoAst(pNode, db.scope, ctx);
          if (!pInfo.complete || pInfo.keys.length !== 1) return null;
          const prop = pInfo.keys[0];
          if (baseInfo.member !== null || FORBIDDEN_NODE_MODULE_MEMBERS.has(prop)) return null;
          baseInfo = { module: baseInfo.module, member: prop };
        }
        return baseInfo;
      }

      return null;
    }

    if (
      tsApi.isPropertyAccessExpression(e) &&
      !e.questionDotToken &&
      tsApi.isIdentifier(e.name)
    ) {
      if (FORBIDDEN_NODE_MODULE_MEMBERS.has(e.name.text)) return null;
      const baseInfo = resolveSafeNodeModuleMember(e.expression, scope, visited);
      if (!baseInfo || baseInfo.member !== null) return null;
      return { module: baseInfo.module, member: e.name.text };
    }

    return null;
  }

  function isSafeStringEncodingLiteral(expr, scope) {
    const res = resolveStaticStringKeysAst(expr, scope, ctx);
    if (!res.complete || res.keys.length !== 1) return false;
    return SAFE_FS_STRING_ENCODINGS.has(res.keys[0].toLowerCase());
  }

  function isSafeStringEncodingArg(expr, scope) {
    const e = unwrapTsExpr(expr);
    if (!e) return false;
    if (isSafeStringEncodingLiteral(e, scope)) return true;
    if (!tsApi.isObjectLiteralExpression(e)) return false;
    let hasEncoding = false;
    for (const prop of e.properties) {
      if (!tsApi.isPropertyAssignment(prop)) return false;
      const info = resolvePropertyNameInfoAst(prop.name, scope, ctx);
      if (!info.complete || info.keys.length !== 1) return false;
      const key = info.keys[0];
      if (key === "encoding") {
        if (!isSafeStringEncodingLiteral(prop.initializer, scope)) return false;
        hasEncoding = true;
      } else if (key === "flag") {
        const flagRes = resolveStaticStringKeysAst(prop.initializer, scope, ctx);
        if (
          !flagRes.complete ||
          flagRes.keys.length !== 1 ||
          !SAFE_FS_READONLY_FLAGS.has(flagRes.keys[0])
        ) {
          return false;
        }
      } else {
        return false;
      }
    }
    return hasEncoding;
  }

  function isSafeNewUrlExpr(expr, scope, env, depth, visitedSlots) {
    const e = unwrapTsExpr(expr);
    if (!e || !tsApi.isNewExpression(e)) return false;
    if (!isUnshadowedGlobalRootIdent(e.expression, "URL", scope, ctx)) return false;
    const args = e.arguments ?? [];
    if (args.length < 1 || args.length > 2) return false;
    if (args.some((a) => tsApi.isSpreadElement(a))) return false;
    for (const arg of args) {
      if (evalPrimitiveKind(arg, scope, env, depth + 1, visitedSlots) !== "string") return false;
    }
    return true;
  }

  function evalPrimitiveKind(expr, scope, env, depth = 0, visitedSlots = new Set()) {
    if (depth > 16) return null;
    const e = unwrapTsExpr(expr);
    if (!e) return null;

    if (tsApi.isStringLiteral(e) || tsApi.isNoSubstitutionTemplateLiteral(e)) {
      return "string";
    }

    if (tsApi.isTemplateExpression(e)) {
      for (const span of e.templateSpans) {
        if (evalPrimitiveKind(span.expression, scope, env, depth + 1, visitedSlots) === null) {
          return null;
        }
      }
      return "string";
    }

    if (
      tsApi.isNumericLiteral(e) ||
      e.kind === tsApi.SyntaxKind.TrueKeyword ||
      e.kind === tsApi.SyntaxKind.FalseKeyword ||
      e.kind === tsApi.SyntaxKind.NullKeyword
    ) {
      return "primitive";
    }

    if (tsApi.isPrefixUnaryExpression(e)) {
      if (
        e.operator === tsApi.SyntaxKind.PlusToken ||
        e.operator === tsApi.SyntaxKind.MinusToken ||
        e.operator === tsApi.SyntaxKind.ExclamationToken
      ) {
        return evalPrimitiveKind(e.operand, scope, env, depth + 1, visitedSlots) !== null
          ? "primitive"
          : null;
      }
      return null;
    }

    if (tsApi.isConditionalExpression(e)) {
      if (evalPrimitiveKind(e.condition, scope, env, depth + 1, visitedSlots) === null) {
        return null;
      }
      const tKind = evalPrimitiveKind(e.whenTrue, scope, env, depth + 1, visitedSlots);
      const fKind = evalPrimitiveKind(e.whenFalse, scope, env, depth + 1, visitedSlots);
      if (tKind === null || fKind === null) return null;
      return tKind === "string" && fKind === "string" ? "string" : "primitive";
    }

    if (tsApi.isBinaryExpression(e)) {
      const op = e.operatorToken.kind;
      if (op === tsApi.SyntaxKind.PlusToken) {
        const lKind = evalPrimitiveKind(e.left, scope, env, depth + 1, visitedSlots);
        const rKind = evalPrimitiveKind(e.right, scope, env, depth + 1, visitedSlots);
        if (lKind === null || rKind === null) return null;
        return lKind === "string" || rKind === "string" ? "string" : "primitive";
      }
      if (
        op === tsApi.SyntaxKind.QuestionQuestionToken ||
        op === tsApi.SyntaxKind.BarBarToken ||
        op === tsApi.SyntaxKind.AmpersandAmpersandToken
      ) {
        const lKind = evalPrimitiveKind(e.left, scope, env, depth + 1, visitedSlots);
        const rKind = evalPrimitiveKind(e.right, scope, env, depth + 1, visitedSlots);
        if (lKind === null || rKind === null) return null;
        return lKind === "string" && rKind === "string" ? "string" : "primitive";
      }
      return null;
    }

    if (
      tsApi.isPropertyAccessExpression(e) &&
      !e.questionDotToken &&
      tsApi.isIdentifier(e.name) &&
      (e.name.text === "dirname" || e.name.text === "filename" || e.name.text === "url")
    ) {
      const base = unwrapTsExpr(e.expression);
      if (
        base &&
        tsApi.isMetaProperty(base) &&
        base.keywordToken === tsApi.SyntaxKind.ImportKeyword &&
        hasOnlyPlainImportMetaReads(ctx)
      ) {
        return "string";
      }
    }

    if (tsApi.isIdentifier(e)) {
      const slot = ctx.lookupSlot(scope, e.text);
      if (!slot) {
        return e.text === "undefined" ? "primitive" : null;
      }
      if (env.stringParamSlots.has(slot)) return "string";
      if (env.primitiveParamSlots.has(slot)) return "primitive";
      if (visitedSlots.has(slot.id)) return null;
      if (env.localConstKinds.has(slot)) return env.localConstKinds.get(slot);
      if (!isCleanLocalConstValueSlot(slot)) return null;
      const nextVisited = new Set(visitedSlots);
      nextVisited.add(slot.id);
      return evalPrimitiveKind(slot.values[0].expr, slot.values[0].scope, env, depth + 1, nextVisited);
    }

    if (tsApi.isCallExpression(e)) {
      if (e.arguments.some((a) => tsApi.isSpreadElement(a))) return null;
      const callee = unwrapTsExpr(e.expression);
      if (!callee) return null;

      // Safe unshadowed String(primitive)
      if (
        e.arguments.length === 1 &&
        isUnshadowedGlobalRootIdent(callee, "String", scope, ctx) &&
        evalPrimitiveKind(e.arguments[0], scope, env, depth + 1, visitedSlots) !== null
      ) {
        return "string";
      }

      // Safe node:path / node:url / node:fs calls
      const modMember = resolveSafeNodeModuleMember(callee, scope);
      if (modMember && modMember.member) {
        if (
          modMember.module === "node:path" &&
          SAFE_NODE_PATH_STRING_METHODS.has(modMember.member)
        ) {
          if (e.arguments.length < 1) return null;
          for (const arg of e.arguments) {
            if (evalPrimitiveKind(arg, scope, env, depth + 1, visitedSlots) !== "string") {
              return null;
            }
          }
          return "string";
        }
        if (modMember.module === "node:url" && modMember.member === "fileURLToPath") {
          if (e.arguments.length !== 1) return null;
          const a0 = e.arguments[0];
          if (
            evalPrimitiveKind(a0, scope, env, depth + 1, visitedSlots) === "string" ||
            isSafeNewUrlExpr(a0, scope, env, depth + 1, visitedSlots)
          ) {
            return "string";
          }
          return null;
        }
        if (modMember.module === "node:fs" && modMember.member === "readFileSync") {
          if (e.arguments.length !== 2) return null;
          const pathArg = e.arguments[0];
          const pathOk =
            evalPrimitiveKind(pathArg, scope, env, depth + 1, visitedSlots) === "string" ||
            isSafeNewUrlExpr(pathArg, scope, env, depth + 1, visitedSlots);
          if (!pathOk) return null;
          if (!isSafeStringEncodingArg(e.arguments[1], scope)) return null;
          return "string";
        }
        return null;
      }

      // Pure string-returning prototype methods on a provably-string receiver
      if (
        tsApi.isPropertyAccessExpression(callee) &&
        !callee.questionDotToken &&
        tsApi.isIdentifier(callee.name) &&
        SAFE_FROM_ENTRIES_STRING_METHODS.has(callee.name.text)
      ) {
        if (evalPrimitiveKind(callee.expression, scope, env, depth + 1, visitedSlots) !== "string") {
          return null;
        }
        const mName = callee.name.text;
        if (mName === "replace" || mName === "replaceAll") {
          if (e.arguments.length !== 2) return null;
          const a0 = unwrapTsExpr(e.arguments[0]);
          const a0Ok = Boolean(
            a0 &&
              (tsApi.isRegularExpressionLiteral(a0) ||
                evalPrimitiveKind(a0, scope, env, depth + 1, visitedSlots) === "string"),
          );
          if (!a0Ok) return null;
          if (evalPrimitiveKind(e.arguments[1], scope, env, depth + 1, visitedSlots) !== "string") {
            return null;
          }
          return "string";
        }
        if (
          mName === "trim" ||
          mName === "trimStart" ||
          mName === "trimEnd" ||
          mName === "toLowerCase" ||
          mName === "toUpperCase"
        ) {
          return e.arguments.length === 0 ? "string" : null;
        }
        if (mName === "slice" || mName === "substring") {
          if (e.arguments.length < 1 || e.arguments.length > 2) return null;
          for (const arg of e.arguments) {
            if (evalPrimitiveKind(arg, scope, env, depth + 1, visitedSlots) === null) return null;
          }
          return "string";
        }
      }
    }

    return null;
  }

  function unwrapCleanSingleUseExpr(expr, scope, visitedSlots = new Set()) {
    let cur = unwrapTsExpr(expr);
    let curScope = scope;
    while (cur && tsApi.isIdentifier(cur)) {
      const slot = ctx.lookupSlot(curScope, cur.text);
      if (!slot || visitedSlots.has(slot.id)) return null;
      if (!isSingleUseUnescapedConstSlot(slot, cur)) return null;
      visitedSlots.add(slot.id);
      cur = unwrapTsExpr(slot.values[0].expr);
      curScope = slot.values[0].scope;
    }
    return cur ? { expr: cur, scope: curScope } : null;
  }

  function isSafeFsOptionsObject(expr, scope, env, { allowStringArrayValues = false } = {}) {
    const e = unwrapTsExpr(expr);
    if (!e || !tsApi.isObjectLiteralExpression(e)) return false;
    for (const prop of e.properties) {
      let key = null;
      let valExpr = null;
      if (tsApi.isPropertyAssignment(prop)) {
        const info = resolvePropertyNameInfoAst(prop.name, scope, ctx);
        if (!info.complete || info.keys.length !== 1) return false;
        key = info.keys[0];
        valExpr = prop.initializer;
      } else if (tsApi.isShorthandPropertyAssignment(prop)) {
        key = prop.name.text;
        valExpr = prop.name;
      } else {
        return false;
      }
      if (key === "withFileTypes") {
        const val = unwrapTsExpr(valExpr);
        if (!val || val.kind !== tsApi.SyntaxKind.FalseKeyword) return false;
        continue;
      }
      if (key === "encoding") {
        if (!isSafeStringEncodingLiteral(valExpr, scope)) return false;
        continue;
      }
      if (evalPrimitiveKind(valExpr, scope, env) !== null) continue;
      if (key === "cwd" && isSafeNewUrlExpr(valExpr, scope, env, 0, new Set())) continue;
      if (allowStringArrayValues) {
        const arr = unwrapTsExpr(valExpr);
        if (
          arr &&
          tsApi.isArrayLiteralExpression(arr) &&
          arr.elements.every(
            (el) =>
              !tsApi.isSpreadElement(el) &&
              !tsApi.isOmittedExpression(el) &&
              evalPrimitiveKind(el, scope, env) === "string",
          )
        ) {
          continue;
        }
      }
      return false;
    }
    return true;
  }

  function isPureComparatorExpr(expr, scope, cmpEnv, depth = 0) {
    if (depth > 16) return false;
    const e = unwrapTsExpr(expr);
    if (!e) return false;
    if (evalPrimitiveKind(e, scope, cmpEnv, depth + 1) !== null) return true;
    if (tsApi.isBinaryExpression(e)) {
      const op = e.operatorToken.kind;
      if (
        op === tsApi.SyntaxKind.LessThanToken ||
        op === tsApi.SyntaxKind.LessThanEqualsToken ||
        op === tsApi.SyntaxKind.GreaterThanToken ||
        op === tsApi.SyntaxKind.GreaterThanEqualsToken ||
        op === tsApi.SyntaxKind.EqualsEqualsEqualsToken ||
        op === tsApi.SyntaxKind.ExclamationEqualsEqualsToken ||
        op === tsApi.SyntaxKind.MinusToken ||
        op === tsApi.SyntaxKind.BarBarToken ||
        op === tsApi.SyntaxKind.AmpersandAmpersandToken ||
        op === tsApi.SyntaxKind.QuestionQuestionToken
      ) {
        return (
          isPureComparatorExpr(e.left, scope, cmpEnv, depth + 1) &&
          isPureComparatorExpr(e.right, scope, cmpEnv, depth + 1)
        );
      }
      return false;
    }
    if (tsApi.isConditionalExpression(e)) {
      return (
        isPureComparatorExpr(e.condition, scope, cmpEnv, depth + 1) &&
        isPureComparatorExpr(e.whenTrue, scope, cmpEnv, depth + 1) &&
        isPureComparatorExpr(e.whenFalse, scope, cmpEnv, depth + 1)
      );
    }
    if (tsApi.isCallExpression(e) && !e.arguments.some((a) => tsApi.isSpreadElement(a))) {
      const callee = unwrapTsExpr(e.expression);
      if (
        callee &&
        tsApi.isPropertyAccessExpression(callee) &&
        !callee.questionDotToken &&
        tsApi.isIdentifier(callee.name) &&
        callee.name.text === "localeCompare" &&
        e.arguments.length === 1 &&
        evalPrimitiveKind(callee.expression, scope, cmpEnv, depth + 1) === "string" &&
        evalPrimitiveKind(e.arguments[0], scope, cmpEnv, depth + 1) === "string"
      ) {
        return true;
      }
    }
    return false;
  }

  function isPureSortComparatorFn(expr, elemKind) {
    const fn = unwrapTsExpr(expr);
    if (!fn || (!tsApi.isArrowFunction(fn) && !tsApi.isFunctionExpression(fn))) return false;
    if (fn.asteriskToken || hasAsyncModifier(fn)) return false;
    if (fn.parameters.length !== 2) return false;
    const fnScope = ctx.nodeToScope.get(fn) ?? argScope;
    const cmpEnv = {
      stringParamSlots: new Set(),
      primitiveParamSlots: new Set(),
      localConstKinds: new Map(),
    };
    for (const param of fn.parameters) {
      if (param.dotDotDotToken || param.initializer || !tsApi.isIdentifier(param.name)) {
        return false;
      }
      const pSlot = ctx.lookupSlot(fnScope, param.name.text);
      if (
        !pSlot ||
        pSlot.values.length > 0 ||
        pSlot.propWrites.length > 0 ||
        pSlot.assignCalls.length > 0 ||
        pSlot.destructuredBindings.length > 0 ||
        (allSlotRefs.get(pSlot) ?? []).some((ref) =>
          isWriteTargetNode(unwrapTransparentWrappersUp(ref)),
        )
      ) {
        return false;
      }
      if (elemKind === "string") cmpEnv.stringParamSlots.add(pSlot);
      else cmpEnv.primitiveParamSlots.add(pSlot);
    }
    const bodyScope = ctx.nodeToScope.get(fn.body) ?? fnScope;
    if (!tsApi.isBlock(fn.body)) {
      return isPureComparatorExpr(fn.body, bodyScope, cmpEnv);
    }
    if (fn.body.statements.length !== 1) return false;
    const onlyStmt = fn.body.statements[0];
    if (!tsApi.isReturnStatement(onlyStmt) || !onlyStmt.expression) return false;
    return isPureComparatorExpr(onlyStmt.expression, bodyScope, cmpEnv);
  }

  const emptyEnv = {
    stringParamSlots: new Set(),
    primitiveParamSlots: new Set(),
    localConstKinds: new Map(),
  };

  function resolveSafeBaseIterableKind(expr, scope, visitedSlots = new Set()) {
    const resolved = unwrapCleanSingleUseExpr(expr, scope, visitedSlots);
    if (!resolved) return null;
    const e = resolved.expr;
    const s = resolved.scope;

    // Pure chain steps: .sort(...) / .reverse() / .slice(...)
    if (tsApi.isCallExpression(e) && !e.arguments.some((a) => tsApi.isSpreadElement(a))) {
      const callee = unwrapTsExpr(e.expression);
      if (
        callee &&
        tsApi.isPropertyAccessExpression(callee) &&
        !callee.questionDotToken &&
        tsApi.isIdentifier(callee.name)
      ) {
        const mName = callee.name.text;
        if (mName === "sort" || mName === "reverse" || mName === "slice") {
          const innerKind = resolveSafeBaseIterableKind(callee.expression, s, visitedSlots);
          if (!innerKind) return null;
          if (mName === "reverse") {
            return e.arguments.length === 0 ? innerKind : null;
          }
          if (mName === "slice") {
            if (e.arguments.length > 2) return null;
            for (const arg of e.arguments) {
              if (evalPrimitiveKind(arg, s, emptyEnv) === null) return null;
            }
            return innerKind;
          }
          if (mName === "sort") {
            if (e.arguments.length === 0) return innerKind;
            if (e.arguments.length === 1 && isPureSortComparatorFn(e.arguments[0], innerKind)) {
              return innerKind;
            }
            return null;
          }
        }
      }

      // Base Case B1: NodeFS.globSync(...) or NodeFS.readdirSync(...)
      const modMember = resolveSafeNodeModuleMember(callee, s);
      if (modMember && modMember.module === "node:fs") {
        if (modMember.member === "globSync") {
          if (e.arguments.length < 1 || e.arguments.length > 2) return null;
          const pat = unwrapTsExpr(e.arguments[0]);
          const patOk =
            evalPrimitiveKind(pat, s, emptyEnv) === "string" ||
            Boolean(
              pat &&
                tsApi.isArrayLiteralExpression(pat) &&
                pat.elements.every(
                  (el) =>
                    !tsApi.isSpreadElement(el) &&
                    !tsApi.isOmittedExpression(el) &&
                    evalPrimitiveKind(el, s, emptyEnv) === "string",
                ),
            );
          if (!patOk) return null;
          if (
            e.arguments.length === 2 &&
            !isSafeFsOptionsObject(e.arguments[1], s, emptyEnv, { allowStringArrayValues: true })
          ) {
            return null;
          }
          return "string";
        }
        if (modMember.member === "readdirSync") {
          if (e.arguments.length < 1 || e.arguments.length > 2) return null;
          const dirOk =
            evalPrimitiveKind(e.arguments[0], s, emptyEnv) === "string" ||
            isSafeNewUrlExpr(e.arguments[0], s, emptyEnv, 0, new Set());
          if (!dirOk) return null;
          if (
            e.arguments.length === 2 &&
            !isSafeStringEncodingLiteral(e.arguments[1], s) &&
            !isSafeFsOptionsObject(e.arguments[1], s, emptyEnv)
          ) {
            return null;
          }
          return "string";
        }
      }
      return null;
    }

    // Base Case B2: inline literal array of primitives
    if (tsApi.isArrayLiteralExpression(e)) {
      let allStrings = e.elements.length > 0;
      for (const el of e.elements) {
        if (tsApi.isSpreadElement(el) || tsApi.isOmittedExpression(el)) return null;
        const k = evalPrimitiveKind(el, s, emptyEnv);
        if (k === null) return null;
        if (k !== "string") allStrings = false;
      }
      return allStrings ? "string" : "primitive";
    }

    return null;
  }

  function isValidTupleLiteral(expr, scope, env) {
    const pair = unwrapTsExpr(expr);
    if (!pair || !tsApi.isArrayLiteralExpression(pair) || pair.elements.length !== 2) return false;
    if (
      tsApi.isSpreadElement(pair.elements[0]) ||
      tsApi.isOmittedExpression(pair.elements[0]) ||
      tsApi.isSpreadElement(pair.elements[1]) ||
      tsApi.isOmittedExpression(pair.elements[1])
    ) {
      return false;
    }
    return (
      evalPrimitiveKind(pair.elements[0], scope, env) !== null &&
      evalPrimitiveKind(pair.elements[1], scope, env) !== null
    );
  }

  const resolvedArg0 = unwrapCleanSingleUseExpr(arg0, argScope);
  if (!resolvedArg0) return false;
  const e = resolvedArg0.expr;
  const s = resolvedArg0.scope;

  // Shape A: Literal entries array `[ [keyExpr, valExpr], ... ]`
  if (tsApi.isArrayLiteralExpression(e)) {
    for (const el of e.elements) {
      if (tsApi.isSpreadElement(el) || tsApi.isOmittedExpression(el)) return false;
      if (!isValidTupleLiteral(el, s, emptyEnv)) return false;
    }
    return true;
  }

  // Shape B: `<safeIterable>[.sort/.reverse/.slice]*.map((param[, idx]) => [keyExpr, valExpr])`
  if (tsApi.isCallExpression(e) && !e.arguments.some((a) => tsApi.isSpreadElement(a))) {
    const callee = unwrapTsExpr(e.expression);
    if (
      !callee ||
      !tsApi.isPropertyAccessExpression(callee) ||
      callee.questionDotToken ||
      !tsApi.isIdentifier(callee.name) ||
      callee.name.text !== "map"
    ) {
      return false;
    }
    if (e.arguments.length !== 1) return false;
    const elemKind = resolveSafeBaseIterableKind(callee.expression, s);
    if (!elemKind) return false;

    const cb = unwrapTsExpr(e.arguments[0]);
    if (!cb || (!tsApi.isArrowFunction(cb) && !tsApi.isFunctionExpression(cb))) return false;
    if (cb.asteriskToken || hasAsyncModifier(cb)) return false;
    if (cb.parameters.length < 1 || cb.parameters.length > 2) return false;

    const cbScope = ctx.nodeToScope.get(cb) ?? s;
    const cbEnv = {
      stringParamSlots: new Set(),
      primitiveParamSlots: new Set(),
      localConstKinds: new Map(),
    };
    for (let pi = 0; pi < cb.parameters.length; pi += 1) {
      const param = cb.parameters[pi];
      if (param.dotDotDotToken || param.initializer || !tsApi.isIdentifier(param.name)) {
        return false;
      }
      const pSlot = ctx.lookupSlot(cbScope, param.name.text);
      if (
        !pSlot ||
        pSlot.values.length > 0 ||
        pSlot.propWrites.length > 0 ||
        pSlot.assignCalls.length > 0 ||
        pSlot.destructuredBindings.length > 0 ||
        (allSlotRefs.get(pSlot) ?? []).some((ref) =>
          isWriteTargetNode(unwrapTransparentWrappersUp(ref)),
        )
      ) {
        return false;
      }
      if (pi === 0 && elemKind === "string") cbEnv.stringParamSlots.add(pSlot);
      else cbEnv.primitiveParamSlots.add(pSlot);
    }

    const bodyScope = ctx.nodeToScope.get(cb.body) ?? cbScope;
    if (!tsApi.isBlock(cb.body)) {
      return isValidTupleLiteral(cb.body, bodyScope, cbEnv);
    }
    const stmts = cb.body.statements;
    if (stmts.length === 0) return false;
    for (let si = 0; si < stmts.length - 1; si += 1) {
      const stmt = stmts[si];
      if (!tsApi.isVariableStatement(stmt)) return false;
      if ((stmt.declarationList.flags & tsApi.NodeFlags.Const) === 0) return false;
      for (const decl of stmt.declarationList.declarations) {
        if (!tsApi.isIdentifier(decl.name) || !decl.initializer) return false;
        const dScope = ctx.nodeToScope.get(decl) ?? bodyScope;
        const dSlot = ctx.lookupSlot(dScope, decl.name.text);
        if (!isCleanLocalConstValueSlot(dSlot)) return false;
        const dKind = evalPrimitiveKind(decl.initializer, dScope, cbEnv);
        if (dKind === null) return false;
        cbEnv.localConstKinds.set(dSlot, dKind);
      }
    }
    const lastStmt = stmts[stmts.length - 1];
    if (!tsApi.isReturnStatement(lastStmt) || !lastStmt.expression) return false;
    return isValidTupleLiteral(lastStmt.expression, bodyScope, cbEnv);
  }

  return false;
}

function auditDefineReachabilityAndEscapes(ctx, outKeys, unresolved, {
  auditedPropWrites,
  auditedAssignCalls,
}) {
  const defineReachableSlots = new Set();
  const reportedUnknownWriteSlots = new Set();

  let converge = true;
  while (converge) {
    converge = false;
    const prevSize = defineReachableSlots.size;

    for (const s of ctx.resolvedDefineSlots) defineReachableSlots.add(s);
    for (const s of ctx.defineNamedVars) {
      if (s.values.some((v) => exprUnwrapsToObjectLiteral(v.expr))) {
        defineReachableSlots.add(s);
      }
    }
    for (const s of ctx.destructuredDefineSlots) defineReachableSlots.add(s);
    for (const s of ctx.paramPropDefineSlots) defineReachableSlots.add(s);
    for (const s of ctx.allSlots) {
      if (s.values.some((v) => exprContainsDirectDefineRead(v.expr, v.scope, ctx))) {
        defineReachableSlots.add(s);
      }
    }

    let changed = true;
    while (changed) {
      changed = false;
      for (const slot of ctx.allSlots) {
        if (defineReachableSlots.has(slot)) continue;
        if (
          slot.values.some((v) =>
            exprCanAliasDefineSlot(v.expr, v.scope, ctx, defineReachableSlots),
          )
        ) {
          defineReachableSlots.add(slot);
          changed = true;
        }
      }
    }

    for (const slot of [...defineReachableSlots]) {
      if (slot.hasNonDestructuredDefineUnknownWrite && !reportedUnknownWriteSlots.has(slot)) {
        reportedUnknownWriteSlots.add(slot);
        unresolved.push(`unresolved mutation on define-reachable identifier "${slot.name}"`);
      }
      for (const pw of slot.propWrites) {
        if (auditedPropWrites.has(pw)) continue;
        auditedPropWrites.add(pw);
        auditPropWrite(pw, ctx, outKeys, unresolved);
        converge = true;
      }
      for (const ac of slot.assignCalls) {
        if (auditedAssignCalls.has(ac)) continue;
        auditedAssignCalls.add(ac);
        if (ac.isDefineProperties) {
          for (const src of ac.sources) {
            extractKeysFromDefinePropertiesAst(src, ac.scope, ctx, outKeys, new Set(), unresolved);
          }
        } else {
          for (const src of ac.sources) {
            extractKeysFromDefineAst(src, ac.scope, ctx, outKeys, new Set(), unresolved);
          }
        }
        converge = true;
      }
    }

    if (defineReachableSlots.size !== prevSize) {
      converge = true;
    } else {
      for (const s of ctx.resolvedDefineSlots) {
        if (!defineReachableSlots.has(s)) {
          converge = true;
          break;
        }
      }
    }
  }

  function detectUnsafeProcessUsage() {
    function isSafeEnvBoolParent(envNode) {
      const ep = envNode.parent;
      if (!ep) return false;
      if (tsApi.isTypeOfExpression(ep) || tsApi.isVoidExpression(ep)) return true;
      if (tsApi.isPrefixUnaryExpression(ep) && ep.operator === tsApi.SyntaxKind.ExclamationToken) {
        return true;
      }
      if (tsApi.isBinaryExpression(ep)) {
        const op = ep.operatorToken.kind;
        if (
          op === tsApi.SyntaxKind.EqualsEqualsEqualsToken ||
          op === tsApi.SyntaxKind.ExclamationEqualsEqualsToken
        ) {
          return true;
        }
        if (op === tsApi.SyntaxKind.AmpersandAmpersandToken && ep.left === envNode) {
          let cur = ep;
          while (cur && cur.parent) {
            const p = cur.parent;
            if (
              tsApi.isParenthesizedExpression(p) ||
              tsApi.isAsExpression(p) ||
              tsApi.isSatisfiesExpression(p) ||
              tsApi.isTypeAssertionExpression(p) ||
              tsApi.isNonNullExpression(p)
            ) {
              cur = p;
              continue;
            }
            if (
              tsApi.isBinaryExpression(p) &&
              p.operatorToken.kind === tsApi.SyntaxKind.AmpersandAmpersandToken
            ) {
              cur = p;
              continue;
            }
            if (
              tsApi.isPrefixUnaryExpression(p) &&
              p.operator === tsApi.SyntaxKind.ExclamationToken
            ) {
              return true;
            }
            if (
              (tsApi.isIfStatement(p) || tsApi.isWhileStatement(p) || tsApi.isDoStatement(p)) &&
              p.expression === cur
            ) {
              return true;
            }
            if (tsApi.isForStatement(p) && p.condition === cur) return true;
            if (tsApi.isConditionalExpression(p) && p.condition === cur) return true;
            return false;
          }
          return false;
        }
      }
      if (
        (tsApi.isIfStatement(ep) || tsApi.isWhileStatement(ep) || tsApi.isDoStatement(ep)) &&
        ep.expression === envNode
      ) {
        return true;
      }
      if (tsApi.isForStatement(ep) && ep.condition === envNode) return true;
      if (tsApi.isConditionalExpression(ep) && ep.condition === envNode) return true;
      return false;
    }

    let reportedUnsafeProcess = false;

    function walkProcess(node) {
      if (!node || reportedUnsafeProcess || isSkippableRuntimeNode(node)) return;
      const scope = ctx.nodeToScope.get(node) ?? ctx.rootScope;
      if (tsApi.isCallExpression(node) && isDynamicImportCall(node)) {
        ctx.processUnsafe = true;
        return;
      }
      if (
        tsApi.isIdentifier(node) &&
        node.text === "require" &&
        !isNonValueIdentifierPosition(node) &&
        !ctx.lookupSlot(scope, "require")
      ) {
        ctx.processUnsafe = true;
        return;
      }
      let isProcessRef = false;
      if (
        tsApi.isIdentifier(node) &&
        node.text === "process" &&
        !isNonValueIdentifierPosition(node) &&
        !ctx.lookupSlot(scope, "process")
      ) {
        isProcessRef = true;
      } else if (
        tsApi.isPropertyAccessExpression(node) &&
        tsApi.isIdentifier(node.name) &&
        node.name.text === "process"
      ) {
        const baseOrigin = resolveBuiltinOriginAst(node.expression, scope, ctx);
        if (baseOrigin && baseOrigin.kind === "global") isProcessRef = true;
      } else if (tsApi.isElementAccessExpression(node) && node.argumentExpression) {
        const keyRes = resolveStaticStringKeysAst(node.argumentExpression, scope, ctx);
        if (keyRes.keys.includes("process")) {
          const baseOrigin = resolveBuiltinOriginAst(node.expression, scope, ctx);
          if (baseOrigin && baseOrigin.kind === "global") isProcessRef = true;
        }
      }
      if (isProcessRef) {
        const cur = unwrapTransparentWrappersUp(node);
        const p = cur.parent;
        const pCur = p ? unwrapTransparentWrappersUp(p) : null;
        const okProp =
          p &&
          tsApi.isPropertyAccessExpression(p) &&
          p.expression === cur &&
          tsApi.isIdentifier(p.name) &&
          ALLOWED_PROCESS_READONLY_PROPS.has(p.name.text) &&
          !isWriteTargetExpr(pCur) &&
          !(pCur.parent && tsApi.isCallExpression(pCur.parent) && pCur.parent.expression === pCur);
        if (!okProp) {
          ctx.processUnsafe = true;
          if (!reportedUnsafeProcess) {
            reportedUnsafeProcess = true;
            unresolved.push(
              `unresolved disallowed "process" access "${formatAstSlice(p ?? node, ctx.sf)}"`,
            );
          }
          return;
        }
        if (p.name.text === "env") {
          const envNode = unwrapTransparentWrappersUp(p);
          const ep = envNode.parent;
          const isStaticDefineAccessorProp =
            ep &&
            ((tsApi.isPropertyAccessExpression(ep) &&
              tsApi.isIdentifier(ep.name) &&
              (ep.name.text === "__defineGetter__" || ep.name.text === "__defineSetter__")) ||
              (tsApi.isElementAccessExpression(ep) &&
                ep.argumentExpression &&
                resolveStaticStringKeysAst(
                  ep.argumentExpression,
                  ctx.nodeToScope.get(ep.argumentExpression) ?? scope,
                  ctx,
                ).keys.some((k) => k === "__defineGetter__" || k === "__defineSetter__")));
          const okEnvAccess =
            ep &&
            (tsApi.isPropertyAccessExpression(ep) || tsApi.isElementAccessExpression(ep)) &&
            ep.expression === envNode &&
            !isWriteTargetExpr(unwrapTransparentWrappersUp(ep)) &&
            !isStaticDefineAccessorProp;
          if (!okEnvAccess && !isSafeEnvBoolParent(envNode)) {
            ctx.processUnsafe = true;
            if (!reportedUnsafeProcess) {
              reportedUnsafeProcess = true;
              unresolved.push(
                `unresolved disallowed "process.env" access "${formatAstSlice(ep ?? envNode, ctx.sf)}"`,
              );
            }
            return;
          }
        }
      }
      forEachRuntimeChild(node, walkProcess);
    }

    walkProcess(ctx.sf);
  }

  detectUnsafeProcessUsage();

  const dynElemSlots = new Set();
  for (const s of ctx.allSlots) {
    if (s.values.some((v) => exprHasIncompleteNonNumericElementAccess(v.expr, v.scope, ctx))) {
      dynElemSlots.add(s);
    }
  }
  let dynChanged = true;
  while (dynChanged) {
    dynChanged = false;
    for (const slot of ctx.allSlots) {
      if (dynElemSlots.has(slot)) continue;
      if (slot.values.some((v) => exprCanAliasDefineSlot(v.expr, v.scope, ctx, dynElemSlots))) {
        dynElemSlots.add(slot);
        dynChanged = true;
      }
    }
  }
  for (const slot of dynElemSlots) {
    if (slot.propWrites.length > 0 || slot.assignCalls.length > 0) {
      unresolved.push(
        `unresolved mutation on binding "${slot.name}" initialized from dynamic element access`,
      );
    }
  }

  for (const check of ctx.pendingTargetUnmodeledChecks) {
    for (const uNode of check.nodes) {
      if (subtreeTouchesDefineReachable(uNode, ctx, defineReachableSlots)) {
        unresolved.push(`${check.reasonPrefix} (${formatAstSlice(uNode, ctx.sf)})`);
      }
    }
  }

  // Reuse cached runtime references & local exports; collect `.define` property reads,
  // dynamic-key element reads, and define-class meta/proto accesses in one AST walk.
  const { allSlotRefs, exportedSlotSet } = ensureSlotRefsAndExports(ctx);
  const definePropReads = [];
  const dynElemReads = [];
  const checkTrackedClasses = ctx.trackedDefineClasses.size > 0;

  // Review 15 #1: track every slot that ever receives a builtin origin (Object, Reflect,
  // Object.prototype, JSON, or any tracked meta-method) and fail closed on multi-origin/escape.
  const builtinOriginSlots = new Set();

  function exprReceivesBuiltinOrigin(expr, scope, visited = new Set()) {
    const e = unwrapTsExpr(expr);
    if (!e) return false;
    if (tsApi.isIdentifier(e)) {
      const slot = ctx.lookupSlot(scope, e.text);
      if (!slot) {
        return (
          e.text === "Object" ||
          e.text === "Reflect" ||
          e.text === "JSON" ||
          GLOBAL_IDENT_NAMES.has(e.text)
        );
      }
      return builtinOriginSlots.has(slot);
    }
    const direct = resolveBuiltinOriginAst(e, scope, ctx, visited);
    if (direct && (direct.kind === "global" || direct.kind === "root" || direct.kind === "method")) {
      return true;
    }
    if (tsApi.isConditionalExpression(e)) {
      return (
        exprReceivesBuiltinOrigin(e.whenTrue, scope, visited) ||
        exprReceivesBuiltinOrigin(e.whenFalse, scope, visited)
      );
    }
    if (tsApi.isBinaryExpression(e)) {
      const op = e.operatorToken.kind;
      if (
        op === tsApi.SyntaxKind.BarBarToken ||
        op === tsApi.SyntaxKind.QuestionQuestionToken ||
        op === tsApi.SyntaxKind.AmpersandAmpersandToken ||
        op === tsApi.SyntaxKind.CommaToken ||
        isSupportedWriteAssignOp(op)
      ) {
        return (
          exprReceivesBuiltinOrigin(e.left, scope, visited) ||
          exprReceivesBuiltinOrigin(e.right, scope, visited)
        );
      }
    }
    return false;
  }

  let builtinChanged = true;
  while (builtinChanged) {
    builtinChanged = false;
    for (const slot of ctx.allSlots) {
      if (builtinOriginSlots.has(slot)) continue;
      let hit = false;
      for (const val of slot.values) {
        if (exprReceivesBuiltinOrigin(val.expr, val.scope)) {
          hit = true;
          break;
        }
      }
      if (!hit) {
        for (const db of slot.destructuredBindings) {
          if (!db.baseExpr || !db.pathNodes || db.pathNodes.length === 0) continue;
          let curOrigin = resolveBuiltinOriginAst(db.baseExpr, db.scope, ctx);
          if (!curOrigin) continue;
          for (const pNode of db.pathNodes) {
            const info = resolvePropertyNameInfoAst(pNode, db.scope, ctx);
            if (!info.complete || info.keys.length !== 1) {
              curOrigin = null;
              break;
            }
            curOrigin = stepBuiltinOriginProperty(curOrigin, info.keys[0]);
            if (!curOrigin) break;
          }
          if (
            curOrigin &&
            (curOrigin.kind === "global" || curOrigin.kind === "root" || curOrigin.kind === "method")
          ) {
            hit = true;
            break;
          }
        }
      }
      if (hit) {
        slot.hadBuiltinOrigin = true;
        builtinOriginSlots.add(slot);
        builtinChanged = true;
      }
    }
  }

  function isCleanSingleOriginBuiltinSlot(slot) {
    if (!slot) return false;
    if (slot.isParam || slot.isExportedDecl || exportedSlotSet.has(slot)) return false;
    if (slot.hasUnknownOriginWrite) return false;
    if (slot.fnDecls.length > 0 || slot.classDecls.length > 0) return false;
    if (slot.propWrites.length > 0 || slot.assignCalls.length > 0) return false;
    if (slot.values.length + slot.destructuredBindings.length !== 1) return false;
    if (slot.values.length === 1) {
      const vNode = slot.values[0].node;
      if (!vNode || !tsApi.isVariableDeclaration(vNode)) return false;
      const list = vNode.parent;
      const stmt = list ? list.parent : null;
      if (stmt && tsApi.isVariableStatement(stmt) && hasExportModifier(stmt)) return false;
      if (resolveBuiltinOriginAst(slot.values[0].expr, slot.values[0].scope, ctx) === null) {
        return false;
      }
    } else {
      const db = slot.destructuredBindings[0];
      if (!db.isVarDecl) return false;
    }
    return true;
  }

  for (const slot of builtinOriginSlots) {
    if (!isCleanSingleOriginBuiltinSlot(slot)) {
      unresolved.push(
        `unresolved multi-origin, reassigned, or exported builtin binding "${slot.name}"`,
      );
    }
  }

  function isUnexportedVarDeclNode(varDecl) {
    if (!varDecl || !tsApi.isVariableDeclaration(varDecl)) return false;
    const list = varDecl.parent;
    const stmt = list ? list.parent : null;
    return !(stmt && tsApi.isVariableStatement(stmt) && hasExportModifier(stmt));
  }

  function isWriteTargetExpr(cur) {
    const p = cur.parent;
    if (!p) return false;
    if (
      tsApi.isBinaryExpression(p) &&
      p.left === cur &&
      (isSupportedWriteAssignOp(p.operatorToken.kind) || isAnyCompoundAssignOp(p.operatorToken.kind))
    ) {
      return true;
    }
    if (
      (tsApi.isPrefixUnaryExpression(p) || tsApi.isPostfixUnaryExpression(p)) &&
      (p.operator === tsApi.SyntaxKind.PlusPlusToken ||
        p.operator === tsApi.SyntaxKind.MinusMinusToken)
    ) {
      return true;
    }
    if (tsApi.isDeleteExpression(p)) return true;
    if ((tsApi.isForOfStatement(p) || tsApi.isForInStatement(p)) && p.initializer === cur) {
      return true;
    }
    if (isInsideDestructuringTarget(cur)) return true;
    return false;
  }

  function isPermittedModeledMethodUse(node, scope) {
    const cur = unwrapTransparentWrappersUp(node);
    const p = cur.parent;
    if (!p) return false;
    // (a) Direct callee of a modeled CallExpression
    if (tsApi.isCallExpression(p) && p.expression === cur) return true;
    // (a') Receiver of `.call(...)` on a modeled CallExpression
    if (
      (tsApi.isPropertyAccessExpression(p) || tsApi.isElementAccessExpression(p)) &&
      p.expression === cur
    ) {
      const mem = resolveStaticMemberNameAst(p, scope, ctx);
      if (mem && mem.prop === "call") {
        const callCur = unwrapTransparentWrappersUp(p);
        if (callCur.parent && tsApi.isCallExpression(callCur.parent) && callCur.parent.expression === callCur) {
          return true;
        }
      }
      return false;
    }
    // (b) Initializer of a clean single-origin local VariableDeclaration
    if (
      tsApi.isVariableDeclaration(p) &&
      p.initializer === cur &&
      tsApi.isIdentifier(p.name) &&
      isUnexportedVarDeclNode(p)
    ) {
      const varScope = ctx.nodeToScope.get(p) ?? scope;
      const slot = ctx.lookupSlot(varScope, p.name.text);
      return isCleanSingleOriginBuiltinSlot(slot);
    }
    return false;
  }

  function isPermittedBuiltinRootUse(node, origin, scope) {
    const cur = unwrapTransparentWrappersUp(node);
    const p = cur.parent;
    if (!p) return false;
    // Allowlisted property access or single-static-key element access (not mutated)
    if (tsApi.isPropertyAccessExpression(p) && p.expression === cur) {
      if (isWriteTargetExpr(unwrapTransparentWrappersUp(p))) return false;
      if (!tsApi.isIdentifier(p.name)) return false;
      return isAllowedBuiltinProp(origin, p.name.text);
    }
    if (tsApi.isElementAccessExpression(p) && p.expression === cur) {
      if (!p.argumentExpression) return false;
      const keyRes = resolveStaticStringKeysAst(p.argumentExpression, scope, ctx);
      if (!keyRes.complete || keyRes.keys.length !== 1) return false;
      if (isWriteTargetExpr(unwrapTransparentWrappersUp(p))) return false;
      return isAllowedBuiltinProp(origin, keyRes.keys[0]);
    }
    // Clean single-origin local VariableDeclaration alias (`const O = Object`, `const g = globalThis`)
    if (
      tsApi.isVariableDeclaration(p) &&
      p.initializer === cur &&
      tsApi.isIdentifier(p.name) &&
      isUnexportedVarDeclNode(p)
    ) {
      const varScope = ctx.nodeToScope.get(p) ?? scope;
      const slot = ctx.lookupSlot(varScope, p.name.text);
      return isCleanSingleOriginBuiltinSlot(slot);
    }
    // Clean single-origin local ObjectBindingPattern destructuring (`const { assign } = Object`)
    if (
      tsApi.isVariableDeclaration(p) &&
      p.initializer === cur &&
      tsApi.isObjectBindingPattern(p.name) &&
      isUnexportedVarDeclNode(p)
    ) {
      return true;
    }
    // `thisArg` (arg 0) of a modeled `root.method.call(root, ...)` call (never `"global"`)
    if (
      origin.kind === "root" &&
      tsApi.isCallExpression(p) &&
      p.arguments.length >= 1 &&
      p.arguments[0] === cur
    ) {
      const pScope = ctx.nodeToScope.get(p) ?? scope;
      const match = matchBuiltinMetaMethod(unwrapTsExpr(p.expression), pScope, ctx);
      if (
        match &&
        match.mode === "call" &&
        match.argOffset === 1 &&
        match.root === origin.root &&
        !isFailClosedMetaOrigin({ kind: "method", root: match.root, method: match.method })
      ) {
        return true;
      }
    }
    return false;
  }

  function resolveObjectBindingPatternOrigin(patternNode, scope) {
    const pathNodes = [];
    let cur = patternNode;
    while (cur && cur.parent) {
      if (tsApi.isVariableDeclaration(cur.parent) && cur.parent.name === cur) {
        const varDecl = cur.parent;
        if (!varDecl.initializer) return { origin: null, isVarDecl: false, varDecl: null };
        const varScope = ctx.nodeToScope.get(varDecl) ?? scope;
        let origin = resolveBuiltinOriginAst(varDecl.initializer, varScope, ctx);
        if (!origin) return { origin: null, isVarDecl: false, varDecl };
        for (let i = pathNodes.length - 1; i >= 0; i -= 1) {
          const info = resolvePropertyNameInfoAst(pathNodes[i], varScope, ctx);
          if (!info.complete || info.keys.length !== 1) {
            return { origin: null, isVarDecl: false, varDecl, incompletePath: true, baseOrigin: origin };
          }
          origin = stepBuiltinOriginProperty(origin, info.keys[0]);
          if (!origin) return { origin: null, isVarDecl: false, varDecl };
        }
        return { origin, isVarDecl: isUnexportedVarDeclNode(varDecl), varDecl };
      }
      if (tsApi.isBindingElement(cur.parent) && cur.parent.name === cur && cur.parent.parent && tsApi.isObjectBindingPattern(cur.parent.parent)) {
        const el = cur.parent;
        if (el.initializer) return { origin: null, isVarDecl: false, varDecl: null };
        const propNameNode = el.propertyName ?? (tsApi.isIdentifier(el.name) ? el.name : null);
        if (!propNameNode) return { origin: null, isVarDecl: false, varDecl: null };
        pathNodes.push(propNameNode);
        cur = el.parent;
        continue;
      }
      break;
    }
    return { origin: null, isVarDecl: false, varDecl: null };
  }

  function resolveObjectAssignTargetOrigin(objLitNode, scope) {
    const pathNodes = [];
    let cur = objLitNode;
    while (cur && cur.parent) {
      const p = cur.parent;
      if (
        tsApi.isParenthesizedExpression(p) ||
        tsApi.isAsExpression(p) ||
        tsApi.isSatisfiesExpression(p) ||
        tsApi.isTypeAssertionExpression(p) ||
        tsApi.isNonNullExpression(p)
      ) {
        cur = p;
        continue;
      }
      if (tsApi.isBinaryExpression(p) && p.operatorToken.kind === tsApi.SyntaxKind.EqualsToken && p.left === cur) {
        const assignScope = ctx.nodeToScope.get(p) ?? scope;
        let origin = resolveBuiltinOriginAst(p.right, assignScope, ctx);
        if (!origin) return null;
        for (let i = pathNodes.length - 1; i >= 0; i -= 1) {
          const info = resolvePropertyNameInfoAst(pathNodes[i], assignScope, ctx);
          if (!info.complete || info.keys.length !== 1) return null;
          origin = stepBuiltinOriginProperty(origin, info.keys[0]);
          if (!origin) return null;
        }
        return origin;
      }
      if (tsApi.isPropertyAssignment(p) && p.initializer === cur && p.parent && tsApi.isObjectLiteralExpression(p.parent)) {
        pathNodes.push(p.name);
        cur = p.parent;
        continue;
      }
      break;
    }
    return null;
  }

  function isElementAccessWriteTarget(elemNode) {
    const cur = unwrapTransparentWrappersUp(elemNode);
    const p = cur.parent;
    if (!p) return false;
    if (
      tsApi.isBinaryExpression(p) &&
      p.left === cur &&
      (isSupportedWriteAssignOp(p.operatorToken.kind) || isAnyCompoundAssignOp(p.operatorToken.kind))
    ) {
      return true;
    }
    if (
      (tsApi.isPrefixUnaryExpression(p) || tsApi.isPostfixUnaryExpression(p)) &&
      (p.operator === tsApi.SyntaxKind.PlusPlusToken ||
        p.operator === tsApi.SyntaxKind.MinusMinusToken)
    ) {
      return true;
    }
    if (isAssignmentTargetPattern(cur)) return true;
    return false;
  }

  function isDefineFreeObjectLiteralSubtree(objNode, objScope, depth = 0) {
    if (depth > 8 || !objNode || !tsApi.isObjectLiteralExpression(objNode)) return false;
    for (const prop of objNode.properties) {
      if (tsApi.isSpreadAssignment(prop)) return false;
      if (
        tsApi.isGetAccessorDeclaration(prop) ||
        tsApi.isSetAccessorDeclaration(prop) ||
        tsApi.isMethodDeclaration(prop)
      ) {
        return false;
      }
      if (tsApi.isShorthandPropertyAssignment(prop)) {
        if (prop.name.text === "define") return false;
        if (subtreeTouchesDefineReachable(prop.name, ctx, defineReachableSlots)) return false;
        continue;
      }
      if (tsApi.isPropertyAssignment(prop)) {
        const info = resolvePropertyNameInfoAst(prop.name, objScope, ctx);
        if (!info.complete || info.keys.length === 0 || info.keys.includes("define")) return false;
        if (subtreeTouchesDefineReachable(prop.initializer, ctx, defineReachableSlots)) return false;
        const innerInit = unwrapTsExpr(prop.initializer);
        if (innerInit && tsApi.isObjectLiteralExpression(innerInit)) {
          if (!isDefineFreeObjectLiteralSubtree(innerInit, objScope, depth + 1)) return false;
        }
        continue;
      }
      return false;
    }
    return true;
  }

  function isProvablyDefineFreeStaticObject(expr, scope) {
    const target = resolveStaticObjectTargetAst(expr, scope, ctx);
    if (!target || target.kind !== "obj") return false;
    return isDefineFreeObjectLiteralSubtree(target.node, target.scope, 0);
  }

  function collectRefs(node) {
    if (!node || isSkippableRuntimeNode(node)) return;
    const scope = ctx.nodeToScope.get(node) ?? ctx.rootScope;

    // Review 15 #1 & Review 16 #1/#2: fail closed on builtin meta-methods/roots/globals,
    // unconditional meta props, Proxy/eval/Function, and __proto__ object literal keys.
    if (tsApi.isBindingElement(node) && node.parent && tsApi.isObjectBindingPattern(node.parent)) {
      const patInfo = resolveObjectBindingPatternOrigin(node.parent, scope);
      const baseOrigin = patInfo.origin;
      const propNameNode = node.propertyName ?? (tsApi.isIdentifier(node.name) ? node.name : null);
      const info =
        !node.dotDotDotToken && propNameNode
          ? resolvePropertyNameInfoAst(propNameNode, scope, ctx)
          : { keys: [], complete: false };
      if (!node.dotDotDotToken) {
        if (info.keys.some((k) => UNCONDITIONAL_FORBIDDEN_META_PROPS.has(k))) {
          unresolved.push(
            `unresolved destructuring of forbidden meta property "${formatAstSlice(node, ctx.sf)}"`,
          );
        } else if (info.keys.includes("prototype")) {
          const isCleanObjProto = Boolean(
            info.complete &&
              info.keys.length === 1 &&
              baseOrigin &&
              baseOrigin.kind === "root" &&
              baseOrigin.root === "Object" &&
              patInfo.isVarDecl &&
              !node.initializer,
          );
          if (!isCleanObjProto) {
            unresolved.push(
              `unresolved destructuring of "prototype" property "${formatAstSlice(node, ctx.sf)}"`,
            );
          }
        }
      }
      if (baseOrigin && (baseOrigin.kind === "root" || baseOrigin.kind === "global")) {
        const originLabel = baseOrigin.kind === "global" ? "global" : baseOrigin.root;
        if (node.dotDotDotToken) {
          unresolved.push(
            `unresolved rest destructuring of builtin "${originLabel}" "${formatAstSlice(node, ctx.sf)}"`,
          );
        } else {
          if (!info.complete || info.keys.length === 0) {
            unresolved.push(
              `unresolved computed destructuring key on builtin "${originLabel}" "${formatAstSlice(node, ctx.sf)}"`,
            );
          }
          for (const k of info.keys) {
            if (!isAllowedBuiltinProp(baseOrigin, k) || (baseOrigin.kind === "global" && k === "process")) {
              unresolved.push(
                `unresolved destructuring property "${k}" on builtin "${originLabel}" "${formatAstSlice(node, ctx.sf)}"`,
              );
              continue;
            }
            const stepped = stepBuiltinOriginProperty(baseOrigin, k);
            if (!stepped) continue;
            if (isFailClosedMetaOrigin(stepped)) {
              unresolved.push(
                `unresolved builtin meta-method "${stepped.root}.${stepped.method}"`,
              );
            } else if (isModeledOnlyMetaOrigin(stepped)) {
              if (!patInfo.isVarDecl || node.initializer || !tsApi.isIdentifier(node.name)) {
                unresolved.push(
                  `unresolved builtin meta-method "${stepped.root}.${stepped.method}" in destructuring "${formatAstSlice(node, ctx.sf)}"`,
                );
              } else {
                const slot = ctx.lookupSlot(scope, node.name.text);
                if (!isCleanSingleOriginBuiltinSlot(slot)) {
                  unresolved.push(
                    `unresolved builtin meta-method "${stepped.root}.${stepped.method}" bound to non-clean slot "${node.name.text}"`,
                  );
                }
              }
            } else if (stepped.kind === "root" || stepped.kind === "global") {
              const steppedLabel = stepped.kind === "global" ? "global" : stepped.root;
              if (!patInfo.isVarDecl || node.initializer) {
                unresolved.push(
                  `unresolved destructuring of builtin "${steppedLabel}" "${formatAstSlice(node, ctx.sf)}"`,
                );
              } else if (tsApi.isIdentifier(node.name)) {
                const slot = ctx.lookupSlot(scope, node.name.text);
                if (!isCleanSingleOriginBuiltinSlot(slot)) {
                  unresolved.push(
                    `unresolved builtin "${steppedLabel}" bound to non-clean slot "${node.name.text}"`,
                  );
                }
              }
            }
          }
        }
      }
    } else if (
      (tsApi.isPropertyAssignment(node) ||
        tsApi.isShorthandPropertyAssignment(node) ||
        tsApi.isSpreadAssignment(node)) &&
      node.parent &&
      tsApi.isObjectLiteralExpression(node.parent) &&
      isAssignmentTargetPattern(node.parent)
    ) {
      const assignInfo = !tsApi.isSpreadAssignment(node)
        ? resolvePropertyNameInfoAst(node.name, scope, ctx)
        : null;
      if (assignInfo && assignInfo.keys.some(isForbiddenMetaWriteKey)) {
        unresolved.push(
          `unresolved assignment destructuring of forbidden meta property "${formatAstSlice(node, ctx.sf)}"`,
        );
      }
      const baseOrigin = resolveObjectAssignTargetOrigin(node.parent, scope);
      if (baseOrigin && (baseOrigin.kind === "root" || baseOrigin.kind === "global")) {
        const originLabel = baseOrigin.kind === "global" ? "global" : baseOrigin.root;
        if (tsApi.isSpreadAssignment(node)) {
          unresolved.push(
            `unresolved rest destructuring assignment of builtin "${originLabel}" "${formatAstSlice(node, ctx.sf)}"`,
          );
        } else {
          const info = assignInfo;
          if (!info.complete || info.keys.length === 0) {
            unresolved.push(
              `unresolved computed destructuring key on builtin "${originLabel}" "${formatAstSlice(node, ctx.sf)}"`,
            );
          }
          for (const k of info.keys) {
            if (!isAllowedBuiltinProp(baseOrigin, k) || (baseOrigin.kind === "global" && k === "process")) {
              unresolved.push(
                `unresolved assignment destructuring property "${k}" on builtin "${originLabel}" "${formatAstSlice(node, ctx.sf)}"`,
              );
              continue;
            }
            const stepped = stepBuiltinOriginProperty(baseOrigin, k);
            if (!stepped) continue;
            if (isFailClosedMetaOrigin(stepped)) {
              unresolved.push(
                `unresolved builtin meta-method "${stepped.root}.${stepped.method}"`,
              );
            } else if (isModeledOnlyMetaOrigin(stepped)) {
              unresolved.push(
                `unresolved builtin meta-method "${stepped.root}.${stepped.method}" in assignment destructuring "${formatAstSlice(node, ctx.sf)}"`,
              );
            } else if (stepped.kind === "root" || stepped.kind === "global") {
              const steppedLabel = stepped.kind === "global" ? "global" : stepped.root;
              unresolved.push(
                `unresolved assignment destructuring of builtin "${steppedLabel}" "${formatAstSlice(node, ctx.sf)}"`,
              );
            }
          }
        }
      }
    } else if (
      (tsApi.isPropertyAssignment(node) ||
        tsApi.isShorthandPropertyAssignment(node) ||
        tsApi.isGetAccessorDeclaration(node) ||
        tsApi.isSetAccessorDeclaration(node) ||
        tsApi.isMethodDeclaration(node)) &&
      node.parent &&
      tsApi.isObjectLiteralExpression(node.parent) &&
      !isAssignmentTargetPattern(node.parent)
    ) {
      const info = resolvePropertyNameInfoAst(node.name, scope, ctx);
      if (info.keys.includes("__proto__")) {
        unresolved.push(
          `unresolved "__proto__" object literal member "${formatAstSlice(node, ctx.sf)}"`,
        );
      }
    }

    if (
      tsApi.isIdentifier(node) &&
      !isNonValueIdentifierPosition(node) &&
      FORBIDDEN_UNSHADOWED_GLOBALS.has(node.text) &&
      !ctx.lookupSlot(scope, node.text)
    ) {
      unresolved.push(`unresolved global "${node.text}" reference`);
    }

    if (
      tsApi.isPropertyAccessExpression(node) ||
      tsApi.isElementAccessExpression(node) ||
      (tsApi.isIdentifier(node) && !isNonValueIdentifierPosition(node))
    ) {
      const origin = resolveBuiltinOriginAst(node, scope, ctx);
      if (origin) {
        if (isFailClosedMetaOrigin(origin)) {
          unresolved.push(
            `unresolved builtin meta-method "${origin.root}.${origin.method}"`,
          );
        } else if (isModeledOnlyMetaOrigin(origin)) {
          if (!isPermittedModeledMethodUse(node, scope)) {
            unresolved.push(
              `unresolved builtin meta-method "${origin.root}.${origin.method}" in unmodeled position "${formatAstSlice(node.parent ?? node, ctx.sf)}"`,
            );
          }
        } else if (origin.kind === "root" || origin.kind === "global") {
          if (!isPermittedBuiltinRootUse(node, origin, scope)) {
            const originLabel = origin.kind === "global" ? "global" : origin.root;
            unresolved.push(
              `unresolved builtin "${originLabel}" in unmodeled position "${formatAstSlice(node.parent ?? node, ctx.sf)}"`,
            );
          }
        }
      }
    }

    // Review 16 #2: unconditionally ban constructor/__proto__/__lookupGetter__/__lookupSetter__
    // and restrict prototype access to Object.prototype.
    if (tsApi.isPropertyAccessExpression(node) && tsApi.isIdentifier(node.name)) {
      if (UNCONDITIONAL_FORBIDDEN_META_PROPS.has(node.name.text)) {
        unresolved.push(
          `unresolved forbidden meta property ".${node.name.text}" "${formatAstSlice(node, ctx.sf)}"`,
        );
      } else if (node.name.text === "prototype") {
        const baseOrigin = resolveBuiltinOriginAst(node.expression, scope, ctx);
        if (!(baseOrigin && baseOrigin.kind === "root" && baseOrigin.root === "Object")) {
          unresolved.push(
            `unresolved ".prototype" access "${formatAstSlice(node, ctx.sf)}"`,
          );
        }
      }
    } else if (
      tsApi.isElementAccessExpression(node) &&
      node.argumentExpression &&
      !isNumericIndexExpr(node.argumentExpression)
    ) {
      const keyRes = resolveStaticStringKeysAst(node.argumentExpression, scope, ctx);
      if (keyRes.keys.some((k) => UNCONDITIONAL_FORBIDDEN_META_PROPS.has(k))) {
        unresolved.push(
          `unresolved forbidden meta property element access "${formatAstSlice(node, ctx.sf)}"`,
        );
      } else if (keyRes.keys.includes("prototype")) {
        const baseOrigin = resolveBuiltinOriginAst(node.expression, scope, ctx);
        if (
          !(
            keyRes.complete &&
            keyRes.keys.length === 1 &&
            baseOrigin &&
            baseOrigin.kind === "root" &&
            baseOrigin.root === "Object"
          )
        ) {
          unresolved.push(
            `unresolved "prototype" element access "${formatAstSlice(node, ctx.sf)}"`,
          );
        }
      }
      if (checkTrackedClasses && (!keyRes.complete || keyRes.keys.length === 0)) {
        unresolved.push(
          `unresolved ".constructor"/"__proto__" access with define parameter-property class "${formatAstSlice(node, ctx.sf)}"`,
        );
      }
    }

    if (checkTrackedClasses) {
      if (tsApi.isMetaProperty(node) && node.keywordToken === tsApi.SyntaxKind.NewKeyword) {
        unresolved.push('unresolved "new.target" with define parameter-property class');
      } else if (
        tsApi.isBindingElement(node) &&
        node.parent &&
        tsApi.isObjectBindingPattern(node.parent)
      ) {
        if (node.dotDotDotToken) {
          unresolved.push(
            `unresolved rest destructuring with define parameter-property class "${formatAstSlice(node, ctx.sf)}"`,
          );
        } else {
          const propNameNode = node.propertyName ?? node.name;
          const keyRes = resolvePropertyNameInfoAst(propNameNode, scope, ctx);
          if (!keyRes.complete || keyRes.keys.length === 0) {
            unresolved.push(
              `unresolved destructuring ".constructor"/"__proto__" access with define parameter-property class "${formatAstSlice(node, ctx.sf)}"`,
            );
          }
        }
      } else if (
        (tsApi.isPropertyAssignment(node) || tsApi.isShorthandPropertyAssignment(node)) &&
        node.parent &&
        tsApi.isObjectLiteralExpression(node.parent) &&
        isAssignmentTargetPattern(node.parent)
      ) {
        const keyRes = resolvePropertyNameInfoAst(node.name, scope, ctx);
        if (!keyRes.complete || keyRes.keys.length === 0) {
          unresolved.push(
            `unresolved destructuring ".constructor"/"__proto__" access with define parameter-property class "${formatAstSlice(node, ctx.sf)}"`,
          );
        }
      }
    }

    if (tsApi.isPropertyAccessExpression(node) || tsApi.isElementAccessExpression(node)) {
      if (isDirectDefineAccessExpr(node, scope, ctx) && !isDestructuringOrDiscardedAssignLhs(node)) {
        definePropReads.push({ node, scope });
      }
      if (
        tsApi.isElementAccessExpression(node) &&
        node.argumentExpression &&
        !isNumericIndexExpr(node.argumentExpression) &&
        !isElementAccessWriteTarget(node)
      ) {
        const keyRes = resolveStaticStringKeysAst(node.argumentExpression, scope, ctx);
        if (!keyRes.complete || keyRes.keys.length === 0) {
          if (!isUnshadowedProcessEnv(node.expression, scope, ctx)) {
            dynElemReads.push({
              node,
              scope,
              allowOwnEnumerableSpread: isProvablyDefineFreeStaticObject(node.expression, scope),
            });
          }
        }
      }
    }

    forEachRuntimeChild(node, collectRefs);
  }

  collectRefs(ctx.sf);

  function checkSafeJsonStringifyArg0(exprNode) {
    const cur = unwrapTransparentWrappersUp(exprNode);
    const p = cur.parent;
    if (!p || !tsApi.isCallExpression(p)) {
      return { ok: false, isJsonStringify: false, reason: "unresolved Object.fromEntries(...) may alias or construct define keys" };
    }
    const pScope = ctx.nodeToScope.get(p) ?? ctx.rootScope;
    const match = matchBuiltinMetaMethod(unwrapTsExpr(p.expression), pScope, ctx);
    if (!match || match.root !== "JSON" || match.method !== "stringify") {
      return { ok: false, isJsonStringify: false, reason: "unresolved Object.fromEntries(...) may alias or construct define keys" };
    }
    if (match.mode !== "direct") {
      return {
        ok: false,
        isJsonStringify: true,
        reason: "unresolved Object.fromEntries(...) must be consumed by direct JSON.stringify(...)",
      };
    }
    if (p.arguments.some((a) => tsApi.isSpreadElement(a))) {
      return {
        ok: false,
        isJsonStringify: true,
        reason: "unresolved Object.fromEntries(...) passed to JSON.stringify with disallowed replacer/space",
      };
    }
    if (p.arguments.length < 1 || p.arguments.length > 3 || p.arguments[0] !== cur) {
      return {
        ok: false,
        isJsonStringify: true,
        reason: "unresolved Object.fromEntries(...) must be passed as arg[0] of JSON.stringify(...)",
      };
    }
    if (p.arguments.length >= 2) {
      const arg1 = unwrapTsExpr(p.arguments[1]);
      const isSafeNullOrUndef = Boolean(
        arg1 &&
          (arg1.kind === tsApi.SyntaxKind.NullKeyword ||
            (tsApi.isIdentifier(arg1) &&
              arg1.text === "undefined" &&
              !ctx.lookupSlot(pScope, "undefined"))),
      );
      if (!isSafeNullOrUndef) {
        return {
          ok: false,
          isJsonStringify: true,
          reason: "unresolved Object.fromEntries(...) passed to JSON.stringify with disallowed replacer/space",
        };
      }
    }
    if (p.arguments.length === 3) {
      const arg2 = unwrapTsExpr(p.arguments[2]);
      const isSafeSpace = Boolean(
        arg2 &&
          (isPrimitiveLiteralExpr(arg2) ||
            (tsApi.isIdentifier(arg2) &&
              arg2.text === "undefined" &&
              !ctx.lookupSlot(pScope, "undefined"))),
      );
      if (!isSafeSpace) {
        return {
          ok: false,
          isJsonStringify: true,
          reason: "unresolved Object.fromEntries(...) passed to JSON.stringify with disallowed replacer/space",
        };
      }
    }
    return { ok: true, isJsonStringify: true, reason: null };
  }

  function auditStrictlyJsonStringifiedFromEntries(item) {
    if (subtreeTouchesDefineReachable(item.arg0, ctx, defineReachableSlots)) {
      return "unresolved Object.fromEntries(...) argument references define-reachable binding";
    }
    if (
      !isPurePrimitiveEntriesArg0(item.arg0, item.scope, ctx, {
        allSlotRefs,
        exportedSlotSet,
        defineReachableSlots,
      })
    ) {
      return "unresolved Object.fromEntries(...) argument is not a pure primitive-value entries expression";
    }
    const directCheck = checkSafeJsonStringifyArg0(item.node);
    if (directCheck.ok) {
      return null;
    }
    if (directCheck.isJsonStringify) {
      return directCheck.reason;
    }
    const cur = unwrapTransparentWrappersUp(item.node);
    const p = cur.parent;
    if (
      !p ||
      !tsApi.isVariableDeclaration(p) ||
      p.initializer !== cur ||
      !tsApi.isIdentifier(p.name) ||
      !isUnexportedVarDeclNode(p)
    ) {
      return "unresolved Object.fromEntries(...) may alias or construct define keys";
    }
    const varScope = ctx.nodeToScope.get(p) ?? item.scope;
    const slot = ctx.lookupSlot(varScope, p.name.text);
    if (!slot) {
      return "unresolved Object.fromEntries(...) may alias or construct define keys";
    }
    if (defineReachableSlots.has(slot)) {
      return "unresolved Object.fromEntries(...) bound to define-reachable slot";
    }
    if (
      slot.isParam ||
      slot.isExportedDecl ||
      exportedSlotSet.has(slot) ||
      slot.hasUnknownWrite ||
      slot.hasUnknownOriginWrite ||
      slot.hasUninitializedOrHoistedDecl ||
      slot.fnDecls.length > 0 ||
      slot.classDecls.length > 0 ||
      slot.propWrites.length > 0 ||
      slot.assignCalls.length > 0 ||
      slot.values.length !== 1 ||
      slot.values[0].node !== p ||
      slot.destructuredBindings.length > 0
    ) {
      return "unresolved Object.fromEntries(...) may alias or construct define keys";
    }
    const refs = allSlotRefs.get(slot) ?? [];
    if (refs.length === 0) {
      return "unresolved Object.fromEntries(...) may alias or construct define keys";
    }
    for (const ref of refs) {
      const refCheck = checkSafeJsonStringifyArg0(ref);
      if (!refCheck.ok) return refCheck.reason;
    }
    return null;
  }

  for (const item of ctx.pendingFromEntriesChecks) {
    const failureReason = auditStrictlyJsonStringifiedFromEntries(item);
    if (failureReason) {
      unresolved.push(failureReason);
    }
  }

  for (const slot of defineReachableSlots) {
    if (slot.isExportedDecl || exportedSlotSet.has(slot)) {
      unresolved.push(`define-reachable binding "${slot.name}" is exported`);
    }
  }

  // Map var-declared arrow/function expressions to their owning slot so Rule (7) can track call sites
  const varFnExprToSlot = new Map();
  for (const slot of ctx.allSlots) {
    if (slot.fnDecls.length === 0 && slot.values.length === 1 && !slot.hasUnknownWrite) {
      const unwrapped = unwrapTsExpr(slot.values[0].expr);
      if (unwrapped && (tsApi.isArrowFunction(unwrapped) || tsApi.isFunctionExpression(unwrapped))) {
        varFnExprToSlot.set(unwrapped, slot);
      }
    }
  }

  function findEnclosingFunction(node) {
    let cur = node.parent;
    while (cur) {
      if (isFunctionLikeNode(cur)) return cur;
      if (tsApi.isClassDeclaration(cur) || tsApi.isClassExpression(cur) || tsApi.isClassStaticBlockDeclaration(cur)) {
        return null;
      }
      cur = cur.parent;
    }
    return null;
  }

  function isBooleanConditionChain(exprNode) {
    let cur = exprNode;
    while (cur && cur.parent) {
      const p = cur.parent;
      if (
        tsApi.isParenthesizedExpression(p) ||
        tsApi.isAsExpression(p) ||
        tsApi.isSatisfiesExpression(p) ||
        tsApi.isTypeAssertionExpression(p) ||
        tsApi.isNonNullExpression(p)
      ) {
        cur = p;
        continue;
      }
      if (
        (tsApi.isIfStatement(p) || tsApi.isWhileStatement(p) || tsApi.isDoStatement(p)) &&
        p.expression === cur
      ) {
        return true;
      }
      if (tsApi.isForStatement(p) && p.condition === cur) return true;
      if (tsApi.isConditionalExpression(p) && p.condition === cur) return true;
      if (tsApi.isPrefixUnaryExpression(p) && p.operator === tsApi.SyntaxKind.ExclamationToken) {
        return true;
      }
      if (tsApi.isCallExpression(p) && p.arguments.length === 1 && p.arguments[0] === cur) {
        const cal = unwrapTsExpr(p.expression);
        if (cal && tsApi.isIdentifier(cal) && cal.text === "Boolean" && !ctx.lookupSlot(ctx.nodeToScope.get(p) ?? ctx.rootScope, "Boolean")) {
          return true;
        }
      }
      if (
        tsApi.isBinaryExpression(p) &&
        (p.operatorToken.kind === tsApi.SyntaxKind.AmpersandAmpersandToken ||
          p.operatorToken.kind === tsApi.SyntaxKind.BarBarToken)
      ) {
        cur = p;
        continue;
      }
      return false;
    }
    return false;
  }

  function isNonMutatingPropReadAccess(propAccessNode, scope) {
    let propName = null;
    if (tsApi.isPropertyAccessExpression(propAccessNode)) {
      if (!tsApi.isIdentifier(propAccessNode.name)) return false;
      propName = propAccessNode.name.text;
    } else if (tsApi.isElementAccessExpression(propAccessNode) && propAccessNode.argumentExpression) {
      const res = resolveStaticStringKeysAst(propAccessNode.argumentExpression, scope, ctx);
      if (!res.complete || res.keys.length !== 1) return false;
      propName = res.keys[0];
    } else {
      return false;
    }
    if (DISALLOWED_DEFINE_READ_PROPS.has(propName)) return false;

    let cur = propAccessNode;
    while (cur && cur.parent) {
      const p = cur.parent;
      if (
        tsApi.isParenthesizedExpression(p) ||
        tsApi.isAsExpression(p) ||
        tsApi.isSatisfiesExpression(p) ||
        tsApi.isTypeAssertionExpression(p) ||
        tsApi.isNonNullExpression(p)
      ) {
        cur = p;
        continue;
      }
      if (tsApi.isBinaryExpression(p) && isAnyCompoundAssignOp(p.operatorToken.kind) && p.left === cur) {
        return false;
      }
      if (tsApi.isBinaryExpression(p) && p.operatorToken.kind === tsApi.SyntaxKind.EqualsToken && p.left === cur) {
        return false;
      }
      if (
        (tsApi.isPrefixUnaryExpression(p) || tsApi.isPostfixUnaryExpression(p)) &&
        (p.operator === tsApi.SyntaxKind.PlusPlusToken ||
          p.operator === tsApi.SyntaxKind.MinusMinusToken)
      ) {
        return false;
      }
      if (tsApi.isDeleteExpression(p)) return false;
      if (isAssignmentTargetPattern(cur)) return false;
      if (
        (tsApi.isCallExpression(p) || tsApi.isNewExpression(p)) &&
        p.expression === cur
      ) {
        return false;
      }
      if (tsApi.isTaggedTemplateExpression(p) && p.tag === cur) return false;
      if (
        (tsApi.isPropertyAccessExpression(p) || tsApi.isElementAccessExpression(p)) &&
        p.expression === cur
      ) {
        const outerMem = resolveStaticMemberNameAst(p, scope, ctx);
        if (outerMem && (outerMem.prop === "call" || outerMem.prop === "apply" || outerMem.prop === "bind")) {
          return false;
        }
      }
      return true;
    }
    return true;
  }

  function isSafeDefinePositionNode(exprNode, activeFnStack = new Set()) {
    let cur = exprNode;
    while (cur) {
      if (ctx.auditedDefineValueNodes.has(cur)) return true;
      const p = cur.parent;
      if (!p) return false;
      const pScope = ctx.nodeToScope.get(p) ?? ctx.rootScope;

      if (
        tsApi.isParenthesizedExpression(p) ||
        tsApi.isAsExpression(p) ||
        tsApi.isSatisfiesExpression(p) ||
        tsApi.isTypeAssertionExpression(p) ||
        tsApi.isNonNullExpression(p)
      ) {
        cur = p;
        continue;
      }
      if (
        tsApi.isConditionalExpression(p) &&
        (p.whenTrue === cur || p.whenFalse === cur)
      ) {
        cur = p;
        continue;
      }
      if (tsApi.isBinaryExpression(p)) {
        const op = p.operatorToken.kind;
        if (
          (op === tsApi.SyntaxKind.BarBarToken || op === tsApi.SyntaxKind.QuestionQuestionToken) &&
          (p.left === cur || p.right === cur)
        ) {
          cur = p;
          continue;
        }
        if (
          (op === tsApi.SyntaxKind.AmpersandAmpersandToken || op === tsApi.SyntaxKind.CommaToken) &&
          p.right === cur
        ) {
          cur = p;
          continue;
        }
        if (isSupportedWriteAssignOp(op) && p.right === cur) {
          const lhs = unwrapTsExpr(p.left);
          if (lhs && isDirectDefineAccessExpr(lhs, pScope, ctx)) {
            if (isDiscardedExprResult(p)) return true;
            cur = p;
            continue;
          }
          return false;
        }
      }
      if (tsApi.isPropertyAssignment(p) && p.initializer === cur && p.parent && !isAssignmentTargetPattern(p.parent)) {
        const info = resolvePropertyNameInfoAst(p.name, pScope, ctx);
        return Boolean(info.complete && info.keys.length > 0 && info.keys.every((k) => k === "define"));
      }
      if (
        tsApi.isShorthandPropertyAssignment(p) &&
        p.name === cur &&
        p.parent &&
        !isAssignmentTargetPattern(p.parent) &&
        p.name.text === "define"
      ) {
        return true;
      }
      if (
        tsApi.isPropertyDeclaration(p) &&
        p.initializer === cur &&
        !hasDeclareModifier(p)
      ) {
        const info = resolvePropertyNameInfoAst(p.name, pScope, ctx);
        return Boolean(info.complete && info.keys.length > 0 && info.keys.every((k) => k === "define"));
      }
      if (
        tsApi.isParameter(p) &&
        p.initializer === cur &&
        p.parent &&
        tsApi.isConstructorDeclaration(p.parent) &&
        p.parent.body &&
        hasParamPropertyModifier(p) &&
        tsApi.isIdentifier(p.name) &&
        p.name.text === "define"
      ) {
        return true;
      }
      if (
        tsApi.isSpreadAssignment(p) &&
        p.expression === cur &&
        p.parent &&
        tsApi.isObjectLiteralExpression(p.parent) &&
        !isAssignmentTargetPattern(p.parent)
      ) {
        cur = p.parent;
        continue;
      }
      if (tsApi.isCallExpression(p) && p.arguments.includes(cur)) {
        const argIdx = p.arguments.indexOf(cur);
        const match = matchBuiltinMetaMethod(unwrapTsExpr(p.expression), pScope, ctx);
        if (
          match &&
          (match.mode === "direct" || match.mode === "call") &&
          match.root === "Object" &&
          match.method === "assign"
        ) {
          if (argIdx > match.argOffset) {
            const targetArg = p.arguments.length > match.argOffset ? p.arguments[match.argOffset] : null;
            if (targetArg) {
              const tInfo = extractTargetBaseExprs(targetArg, pScope, ctx);
              if (
                tInfo.isDirectDefine ||
                tInfo.slots.some((s) => defineReachableSlots.has(s))
              ) {
                return true;
              }
            }
            cur = p;
            continue;
          }
        }
      }
      if (tsApi.isReturnStatement(p) && p.expression === cur) {
        const fn = findEnclosingFunction(p);
        if (!fn) return false;
        return isSafeLocalDefineHelperFn(fn, activeFnStack);
      }
      if (tsApi.isArrowFunction(p) && p.body === cur) {
        return isSafeLocalDefineHelperFn(p, activeFnStack);
      }
      return false;
    }
    return false;
  }

  function isSafeLocalDefineHelperFn(fnNode, activeFnStack = new Set()) {
    if (!fnNode) return false;
    if (activeFnStack.has(fnNode)) return false;
    const nextStack = new Set(activeFnStack);
    nextStack.add(fnNode);

    if (tsApi.isGetAccessorDeclaration(fnNode)) {
      if (hasDeclareModifier(fnNode) || !fnNode.parent) return false;
      const ownerScope = ctx.nodeToScope.get(fnNode.parent) ?? ctx.rootScope;
      const info = resolvePropertyNameInfoAst(fnNode.name, ownerScope, ctx);
      return Boolean(info.complete && info.keys.includes("define"));
    }

    let fnSlot = null;
    if (tsApi.isFunctionDeclaration(fnNode)) {
      if (hasExportModifier(fnNode) || !fnNode.name) return false;
      const parentScope =
        (fnNode.parent ? ctx.nodeToScope.get(fnNode.parent) : null) ?? ctx.rootScope;
      fnSlot = ctx.lookupSlot(parentScope, fnNode.name.text);
      if (
        !fnSlot ||
        fnSlot.fnDecls.length !== 1 ||
        fnSlot.values.length > 0 ||
        fnSlot.hasUnknownWrite ||
        fnSlot.isExportedDecl ||
        exportedSlotSet.has(fnSlot)
      ) {
        return false;
      }
    } else if (tsApi.isArrowFunction(fnNode) || tsApi.isFunctionExpression(fnNode)) {
      const mappedSlot = varFnExprToSlot.get(fnNode) ?? null;
      if (mappedSlot) {
        fnSlot = mappedSlot;
        if (fnSlot.isExportedDecl || exportedSlotSet.has(fnSlot)) return false;
      } else {
        // Inline IIFE or inline safe define value expression
        let wrap = fnNode;
        while (
          wrap.parent &&
          (tsApi.isParenthesizedExpression(wrap.parent) ||
            tsApi.isAsExpression(wrap.parent) ||
            tsApi.isSatisfiesExpression(wrap.parent) ||
            tsApi.isTypeAssertionExpression(wrap.parent) ||
            tsApi.isNonNullExpression(wrap.parent))
        ) {
          wrap = wrap.parent;
        }
        if (ctx.auditedDefineValueNodes.has(fnNode) || ctx.auditedDefineValueNodes.has(wrap)) {
          return true;
        }
        if (wrap.parent && tsApi.isCallExpression(wrap.parent) && wrap.parent.expression === wrap) {
          return isSafeDefinePositionNode(wrap.parent, nextStack);
        }
        return false;
      }
    } else {
      return false;
    }

    const refs = allSlotRefs.get(fnSlot) ?? [];
    for (const ref of refs) {
      if (ctx.auditedDefineValueNodes.has(ref)) continue;
      let cur = ref;
      while (
        cur.parent &&
        (tsApi.isParenthesizedExpression(cur.parent) ||
          tsApi.isAsExpression(cur.parent) ||
          tsApi.isSatisfiesExpression(cur.parent) ||
          tsApi.isTypeAssertionExpression(cur.parent) ||
          tsApi.isNonNullExpression(cur.parent))
      ) {
        cur = cur.parent;
      }
      if (cur.parent && tsApi.isCallExpression(cur.parent) && cur.parent.expression === cur) {
        if (!isSafeDefinePositionNode(cur.parent, nextStack)) return false;
      } else {
        return false;
      }
    }
    return true;
  }

  function isPermittedDefineUse(startNode, slotOrNull) {
    let cur = startNode;
    while (cur) {
      if (ctx.auditedDefineValueNodes.has(cur) || ctx.superDefinePassthroughArgs.has(cur)) {
        return true;
      }
      const p = cur.parent;
      if (!p) return false;
      const pScope = ctx.nodeToScope.get(p) ?? ctx.rootScope;

      // Transparent wrappers
      if (
        tsApi.isParenthesizedExpression(p) ||
        tsApi.isAsExpression(p) ||
        tsApi.isSatisfiesExpression(p) ||
        tsApi.isTypeAssertionExpression(p) ||
        tsApi.isNonNullExpression(p)
      ) {
        cur = p;
        continue;
      }
      if (tsApi.isConditionalExpression(p)) {
        if (p.condition === cur) return true;
        if (p.whenTrue === cur || p.whenFalse === cur) {
          cur = p;
          continue;
        }
        return false;
      }
      if (tsApi.isBinaryExpression(p)) {
        const op = p.operatorToken.kind;
        if (op === tsApi.SyntaxKind.BarBarToken || op === tsApi.SyntaxKind.QuestionQuestionToken) {
          if (p.left === cur && isBooleanConditionChain(p)) return true;
          cur = p;
          continue;
        }
        if (op === tsApi.SyntaxKind.AmpersandAmpersandToken) {
          if (p.left === cur) {
            return isBooleanConditionChain(p);
          }
          cur = p;
          continue;
        }
        if (op === tsApi.SyntaxKind.CommaToken) {
          if (p.right === cur) {
            cur = p;
            continue;
          }
          return false;
        }
        if (
          op === tsApi.SyntaxKind.EqualsEqualsEqualsToken ||
          op === tsApi.SyntaxKind.ExclamationEqualsEqualsToken ||
          op === tsApi.SyntaxKind.EqualsEqualsToken ||
          op === tsApi.SyntaxKind.ExclamationEqualsToken
        ) {
          return true;
        }
        if (isSupportedWriteAssignOp(op)) {
          if (p.left === cur) {
            // (defs ??= {}) or (config.pack.define ??= {})
            if (isDiscardedExprResult(p)) return true;
            cur = p;
            continue;
          }
          if (p.right === cur) {
            const lhs = unwrapTsExpr(p.left);
            if (lhs && tsApi.isIdentifier(lhs)) {
              if (isDiscardedExprResult(p)) return true;
              cur = p;
              continue;
            }
            if (lhs && isDirectDefineAccessExpr(lhs, pScope, ctx)) {
              if (isDiscardedExprResult(p)) return true;
              cur = p;
              continue;
            }
            return false;
          }
        }
        return false;
      }

      // (1) Value directly audited as a `define` value
      if (
        tsApi.isPropertyAssignment(p) &&
        p.initializer === cur &&
        p.parent &&
        !isAssignmentTargetPattern(p.parent)
      ) {
        const info = resolvePropertyNameInfoAst(p.name, pScope, ctx);
        return Boolean(
          info.complete && info.keys.length > 0 && info.keys.every((k) => k === "define"),
        );
      }
      if (
        tsApi.isShorthandPropertyAssignment(p) &&
        p.name === cur &&
        p.parent &&
        !isAssignmentTargetPattern(p.parent) &&
        p.name.text === "define"
      ) {
        return true;
      }
      if (
        tsApi.isPropertyDeclaration(p) &&
        p.initializer === cur &&
        !hasDeclareModifier(p)
      ) {
        const info = resolvePropertyNameInfoAst(p.name, pScope, ctx);
        return Boolean(
          info.complete && info.keys.length > 0 && info.keys.every((k) => k === "define"),
        );
      }
      if (
        tsApi.isParameter(p) &&
        p.initializer === cur &&
        p.parent &&
        tsApi.isConstructorDeclaration(p.parent) &&
        p.parent.body &&
        hasParamPropertyModifier(p) &&
        tsApi.isIdentifier(p.name) &&
        p.name.text === "define"
      ) {
        return true;
      }

      // (2) SpreadAssignment inside an ObjectLiteralExpression
      if (
        tsApi.isSpreadAssignment(p) &&
        p.expression === cur &&
        p.parent &&
        tsApi.isObjectLiteralExpression(p.parent) &&
        !isAssignmentTargetPattern(p.parent)
      ) {
        return true;
      }

      // (3) Plain VariableDeclaration initializer (`const defs = ...`) on unexported variable
      if (tsApi.isVariableDeclaration(p) && p.initializer === cur && tsApi.isIdentifier(p.name)) {
        const list = p.parent;
        const stmt = list ? list.parent : null;
        if (stmt && tsApi.isVariableStatement(stmt) && hasExportModifier(stmt)) return false;
        return true;
      }

      // (4) Target of modeled property write, (5) direct `__defineGetter__`/`__defineSetter__`, or (6) non-called property read
      if (
        (tsApi.isPropertyAccessExpression(p) || tsApi.isElementAccessExpression(p)) &&
        p.expression === cur
      ) {
        // Check Rule (4): target of supported assignment write (`defs.KEY = ...`)
        let writeLhs = p;
        while (
          writeLhs.parent &&
          (tsApi.isParenthesizedExpression(writeLhs.parent) ||
            tsApi.isAsExpression(writeLhs.parent) ||
            tsApi.isSatisfiesExpression(writeLhs.parent) ||
            tsApi.isTypeAssertionExpression(writeLhs.parent) ||
            tsApi.isNonNullExpression(writeLhs.parent))
        ) {
          writeLhs = writeLhs.parent;
        }
        if (
          writeLhs.parent &&
          tsApi.isBinaryExpression(writeLhs.parent) &&
          isSupportedWriteAssignOp(writeLhs.parent.operatorToken.kind) &&
          writeLhs.parent.left === writeLhs
        ) {
          return true;
        }

        // Check Rule (5): direct `target.__defineGetter__(...)` / `target.__defineSetter__(...)`
        if (
          p.parent &&
          tsApi.isCallExpression(p.parent) &&
          p.parent.expression === p &&
          matchDirectProtoGetterSetter(p, pScope, ctx)
        ) {
          return true;
        }

        // Check Rule (6): non-called read-only property access `defs.FOO`
        return isNonMutatingPropReadAccess(p, pScope);
      }

      // (5) Modeled Object.assign / Object.defineProperty / Reflect.defineProperty / Object.defineProperties / Reflect.set / __defineGetter__.call
      if (tsApi.isCallExpression(p) && p.arguments.includes(cur)) {
        const argIdx = p.arguments.indexOf(cur);
        const match = matchBuiltinMetaMethod(unwrapTsExpr(p.expression), pScope, ctx);
        if (match && (match.mode === "direct" || match.mode === "call")) {
          if (match.root === "Object" && match.method === "assign") {
            if (argIdx > match.argOffset) return true;
            if (argIdx === match.argOffset) {
              if (isDiscardedExprResult(p)) return true;
              cur = p;
              continue;
            }
          }
          if (
            match.root === "Object" &&
            (match.method === "defineProperty" || match.method === "defineProperties") &&
            argIdx === match.argOffset
          ) {
            if (isDiscardedExprResult(p)) return true;
            cur = p;
            continue;
          }
          if (
            match.root === "Reflect" &&
            (match.method === "defineProperty" || match.method === "set") &&
            argIdx === match.argOffset
          ) {
            return true;
          }
          if (
            match.root === "Object.prototype" &&
            (match.method === "__defineGetter__" || match.method === "__defineSetter__") &&
            match.mode === "call" &&
            argIdx === match.argOffset
          ) {
            return true;
          }
        }
        return false;
      }

      // (6) Non-mutating read-only contexts
      if (tsApi.isTypeOfExpression(p) || tsApi.isVoidExpression(p)) {
        return true;
      }
      if (tsApi.isPrefixUnaryExpression(p) && p.operator === tsApi.SyntaxKind.ExclamationToken) {
        return true;
      }
      if (
        (tsApi.isIfStatement(p) || tsApi.isWhileStatement(p) || tsApi.isDoStatement(p)) &&
        p.expression === cur
      ) {
        return true;
      }
      if (tsApi.isForStatement(p) && p.condition === cur) {
        return true;
      }

      // (7) ReturnStatement of a local function ONLY when returned slot was declared inside same function
      //     AND function is not exported, not assigned/escaped, and only called in safe `define:` positions
      if (tsApi.isReturnStatement(p) && p.expression === cur) {
        if (!slotOrNull || slotOrNull.isParam || slotOrNull.isDestructured) return false;
        const fnNode = findEnclosingFunction(p);
        if (!fnNode || slotOrNull.declFnOwner !== fnNode) return false;
        return isSafeLocalDefineHelperFn(fnNode);
      }

      return false;
    }
    return false;
  }

  for (const slot of defineReachableSlots) {
    const refs = allSlotRefs.get(slot) ?? [];
    for (const ref of refs) {
      if (!isPermittedDefineUse(ref, slot)) {
        unresolved.push(
          `define-reachable binding "${slot.name}" escapes into unmodeled context "${formatAstSlice(ref.parent ?? ref, ctx.sf)}"`,
        );
      }
    }
  }

  for (const { node: defNode } of definePropReads) {
    if (!isPermittedDefineUse(defNode, null)) {
      unresolved.push(
        `define property expression "${formatAstSlice(defNode, ctx.sf)}" escapes into unmodeled context "${formatAstSlice(defNode.parent ?? defNode, ctx.sf)}"`,
      );
    }
  }

  function isPermittedDynElemUse(startNode, { allowOwnEnumerableSpread = false } = {}) {
    let cur = startNode;
    while (cur) {
      const p = cur.parent;
      if (!p) return false;
      const pScope = ctx.nodeToScope.get(p) ?? ctx.rootScope;

      if (
        allowOwnEnumerableSpread &&
        tsApi.isSpreadAssignment(p) &&
        p.expression === cur &&
        p.parent &&
        tsApi.isObjectLiteralExpression(p.parent) &&
        !ctx.auditedDefineObjectNodes.has(p.parent)
      ) {
        return true;
      }

      if (
        tsApi.isParenthesizedExpression(p) ||
        tsApi.isAsExpression(p) ||
        tsApi.isSatisfiesExpression(p) ||
        tsApi.isTypeAssertionExpression(p) ||
        tsApi.isNonNullExpression(p)
      ) {
        cur = p;
        continue;
      }
      if (tsApi.isConditionalExpression(p)) {
        if (p.condition === cur) return true;
        if (p.whenTrue === cur || p.whenFalse === cur) {
          cur = p;
          continue;
        }
        return false;
      }
      if (tsApi.isBinaryExpression(p)) {
        const op = p.operatorToken.kind;
        if (op === tsApi.SyntaxKind.BarBarToken || op === tsApi.SyntaxKind.QuestionQuestionToken) {
          if (p.left === cur && isBooleanConditionChain(p)) return true;
          cur = p;
          continue;
        }
        if (op === tsApi.SyntaxKind.AmpersandAmpersandToken) {
          if (p.left === cur) return isBooleanConditionChain(p);
          cur = p;
          continue;
        }
        if (op === tsApi.SyntaxKind.CommaToken) {
          if (p.right === cur) {
            cur = p;
            continue;
          }
          return false;
        }
        if (
          op === tsApi.SyntaxKind.EqualsEqualsEqualsToken ||
          op === tsApi.SyntaxKind.ExclamationEqualsEqualsToken
        ) {
          return true;
        }
        if (op === tsApi.SyntaxKind.EqualsToken) {
          if (p.left === cur) {
            if (isDiscardedExprResult(p)) return true;
            cur = p;
            continue;
          }
          if (p.right === cur) {
            const lhs = unwrapTsExpr(p.left);
            if (lhs && tsApi.isIdentifier(lhs)) {
              if (isDiscardedExprResult(p)) return true;
              cur = p;
              continue;
            }
            return false;
          }
        }
        return false;
      }
      if (tsApi.isTypeOfExpression(p) || tsApi.isVoidExpression(p)) {
        return true;
      }
      if (tsApi.isPrefixUnaryExpression(p) && p.operator === tsApi.SyntaxKind.ExclamationToken) {
        return true;
      }
      if (
        (tsApi.isIfStatement(p) || tsApi.isWhileStatement(p) || tsApi.isDoStatement(p)) &&
        p.expression === cur
      ) {
        return true;
      }
      if (tsApi.isForStatement(p) && p.condition === cur) {
        return true;
      }
      if (
        isUnshadowedCallArg(p, cur, pScope, ctx, (callee, idx, callNode) => {
          return (
            idx === 0 &&
            callNode.arguments.length === 1 &&
            isUnshadowedGlobalRootIdent(callee, "Boolean", pScope, ctx)
          );
        })
      ) {
        return true;
      }
      if (tsApi.isVariableDeclaration(p) && p.initializer === cur && tsApi.isIdentifier(p.name)) {
        const list = p.parent;
        const stmt = list ? list.parent : null;
        if (stmt && tsApi.isVariableStatement(stmt) && hasExportModifier(stmt)) return false;
        return true;
      }
      return false;
    }
    return false;
  }

  for (const { node: dynNode, allowOwnEnumerableSpread } of dynElemReads) {
    if (!isPermittedDynElemUse(dynNode, { allowOwnEnumerableSpread })) {
      unresolved.push(
        `unresolved dynamic element access "${formatAstSlice(dynNode, ctx.sf)}" escapes into unmodeled context`,
      );
    }
  }

  for (const slot of dynElemSlots) {
    if (slot.isExportedDecl || exportedSlotSet.has(slot)) {
      unresolved.push(`dynamic element access binding "${slot.name}" is exported`);
    }
    const refs = allSlotRefs.get(slot) ?? [];
    for (const ref of refs) {
      if (!isPermittedDynElemUse(ref)) {
        unresolved.push(
          `unresolved dynamic element access "${formatAstSlice(ref, ctx.sf)}" escapes into unmodeled context`,
        );
      }
    }
  }

  function isPermittedClassUse(startNode, ownerClsNode) {
    let cur = startNode;
    while (
      cur.parent &&
      (tsApi.isParenthesizedExpression(cur.parent) ||
        tsApi.isAsExpression(cur.parent) ||
        tsApi.isSatisfiesExpression(cur.parent) ||
        tsApi.isTypeAssertionExpression(cur.parent) ||
        tsApi.isNonNullExpression(cur.parent))
    ) {
      cur = cur.parent;
    }
    const p = cur.parent;
    if (!p) return false;
    if (tsApi.isNewExpression(p) && p.expression === cur) {
      return true;
    }
    if (
      tsApi.isExpressionWithTypeArguments(p) &&
      p.expression === cur &&
      p.parent &&
      tsApi.isHeritageClause(p.parent) &&
      p.parent.token === tsApi.SyntaxKind.ExtendsKeyword &&
      p.parent.parent &&
      ctx.trackedDefineClasses.has(p.parent.parent)
    ) {
      return true;
    }
    if (
      ownerClsNode &&
      tsApi.isPropertyAccessExpression(p) &&
      p.expression === cur &&
      tsApi.isIdentifier(p.name) &&
      p.parent &&
      tsApi.isCallExpression(p.parent) &&
      p.parent.expression === p
    ) {
      const methName = p.name.text;
      if (
        ownerClsNode.members.some(
          (m) =>
            hasStaticModifier(m) &&
            tsApi.isMethodDeclaration(m) &&
            Boolean(m.body) &&
            tsApi.isIdentifier(m.name) &&
            m.name.text === methName,
        )
      ) {
        return true;
      }
    }
    return false;
  }

  for (const info of ctx.trackedDefineClasses.values()) {
    if (info.exposedParamIndices.size === 0) continue;
    const clsNode = info.clsNode;
    if (hasExportModifier(clsNode)) {
      unresolved.push(
        `define-param class "${clsNode.name?.text ?? "<anonymous>"}" is exported`,
      );
    }
    if (tsApi.isClassDeclaration(clsNode) && clsNode.name) {
      const clsSlot = ctx.lookupSlot(info.enclosingScope, clsNode.name.text);
      if (
        !clsSlot ||
        clsSlot.classDecls.length !== 1 ||
        clsSlot.values.length > 0 ||
        clsSlot.fnDecls.length > 0
      ) {
        unresolved.push(`define-param class "${clsNode.name.text}" has non-unique binding`);
        continue;
      }
      if (clsSlot.isExportedDecl || exportedSlotSet.has(clsSlot)) {
        unresolved.push(`define-param class "${clsNode.name.text}" is exported`);
      }
      const refs = allSlotRefs.get(clsSlot) ?? [];
      for (const ref of refs) {
        if (!isPermittedClassUse(ref, clsNode)) {
          unresolved.push(
            `define-param class "${clsNode.name.text}" escapes into unmodeled context "${formatAstSlice(ref.parent ?? ref, ctx.sf)}"`,
          );
        }
      }
    } else if (tsApi.isClassExpression(clsNode)) {
      if (clsNode.name) {
        const innerSlot = ctx.lookupSlot(info.innerScope, clsNode.name.text);
        const innerRefs = innerSlot ? allSlotRefs.get(innerSlot) ?? [] : [];
        for (const ref of innerRefs) {
          if (!isPermittedClassUse(ref, clsNode)) {
            unresolved.push(
              `define-param class "${clsNode.name.text}" escapes into unmodeled context "${formatAstSlice(ref.parent ?? ref, ctx.sf)}"`,
            );
          }
        }
      }
      let wrapped = clsNode;
      while (
        wrapped.parent &&
        (tsApi.isParenthesizedExpression(wrapped.parent) ||
          tsApi.isAsExpression(wrapped.parent) ||
          tsApi.isSatisfiesExpression(wrapped.parent) ||
          tsApi.isTypeAssertionExpression(wrapped.parent) ||
          tsApi.isNonNullExpression(wrapped.parent))
      ) {
        wrapped = wrapped.parent;
      }
      const p = wrapped.parent;
      if (isPermittedClassUse(clsNode, clsNode)) {
        // Direct `new (class ...)()` or `class Sub extends (class ...) {}`
      } else if (p && tsApi.isVariableDeclaration(p) && p.initializer === wrapped && tsApi.isIdentifier(p.name)) {
        const varScope = ctx.nodeToScope.get(p) ?? info.enclosingScope;
        const varSlot = ctx.lookupSlot(varScope, p.name.text);
        if (
          !varSlot ||
          varSlot.hasUnknownWrite ||
          varSlot.values.length !== 1 ||
          varSlot.fnDecls.length > 0 ||
          varSlot.classDecls.length > 0
        ) {
          unresolved.push(`define-param class binding "${p.name.text}" is reassigned or ambiguous`);
        } else {
          if (varSlot.isExportedDecl || exportedSlotSet.has(varSlot)) {
            unresolved.push(`define-param class binding "${p.name.text}" is exported`);
          }
          const refs = allSlotRefs.get(varSlot) ?? [];
          for (const ref of refs) {
            if (!isPermittedClassUse(ref, clsNode)) {
              unresolved.push(
                `define-param class binding "${p.name.text}" escapes into unmodeled context "${formatAstSlice(ref.parent ?? ref, ctx.sf)}"`,
              );
            }
          }
        }
      } else {
        unresolved.push(
          `define-param class expression escapes into unmodeled context "${formatAstSlice(p ?? clsNode, ctx.sf)}"`,
        );
      }
    }
  }
}

function isTrustedViteConfigHelperSlot(slot) {
  return Boolean(
    slot &&
      slot.isImported &&
      (slot.importSource === "vite" || slot.importSource === "vite-plus") &&
      (slot.importedName === "defineConfig" || slot.importedName === "mergeConfig"),
  );
}

function unwrapAuditExpr(expr) {
  let cur = expr;
  while (cur) {
    cur = unwrapTsExpr(cur);
    if (cur && tsApi.isAwaitExpression(cur)) {
      cur = cur.expression;
      continue;
    }
    break;
  }
  return cur;
}

function collectFunctionReturnExprs(fnNode, bodyScope, ctx) {
  const body = fnNode?.body;
  if (!body) return [];
  if (!tsApi.isBlock(body)) {
    return [{ expr: body, scope: bodyScope }];
  }
  const returns = [];
  function walk(cur, currentScope) {
    if (!cur || isSkippableRuntimeNode(cur)) return;
    if (cur !== body && isFunctionOrClassBoundary(cur)) return;
    const activeScope = ctx.nodeToScope.get(cur) ?? currentScope;
    if (tsApi.isReturnStatement(cur)) {
      if (cur.expression) returns.push({ expr: cur.expression, scope: activeScope });
      return;
    }
    forEachRuntimeChild(cur, (child) => walk(child, activeScope));
  }
  walk(body, bodyScope);
  return returns;
}

function auditLocalCallableReturns(
  slot,
  refNode,
  ctx,
  unresolved,
  seenSlots,
  depth,
  auditFn,
  label,
) {
  if (!slot || slot.isImported || slot.hasUnknownWrite) return false;
  if (seenSlots.has(slot.id)) return true;
  const nextSeen = new Set(seenSlots);
  nextSeen.add(slot.id);
  let foundCallable = false;
  for (const fnDecl of slot.fnDecls) {
    foundCallable = true;
    const returns = collectFunctionReturnExprs(fnDecl.node, fnDecl.bodyScope, ctx);
    if (returns.length === 0) {
      unresolved.push(`unresolved ${label} helper "${formatAstSlice(refNode, ctx.sf)}"`);
    } else {
      for (const r of returns) {
        auditFn(r.expr, r.scope, ctx, unresolved, nextSeen, depth + 1);
      }
    }
  }
  for (const v of slot.values) {
    const valExpr = unwrapAuditExpr(v.expr);
    if (valExpr && (tsApi.isArrowFunction(valExpr) || tsApi.isFunctionExpression(valExpr))) {
      foundCallable = true;
      const fnScope =
        ctx.nodeToScope.get(valExpr.body) ?? ctx.nodeToScope.get(valExpr) ?? v.scope;
      const returns = collectFunctionReturnExprs(valExpr, fnScope, ctx);
      if (returns.length === 0) {
        unresolved.push(`unresolved ${label} helper "${formatAstSlice(refNode, ctx.sf)}"`);
      } else {
        for (const r of returns) {
          auditFn(r.expr, r.scope, ctx, unresolved, nextSeen, depth + 1);
        }
      }
    } else {
      return false;
    }
  }
  return foundCallable;
}

function checkConfigSpreadExpr(expr, scope, ctx, unresolved, seenSlots = new Set(), depth = 0) {
  if (depth > 16) {
    unresolved.push(`unresolved deeply nested config spread "${formatAstSlice(expr, ctx.sf)}"`);
    return;
  }
  const e = unwrapAuditExpr(expr);
  if (!e) return;
  if (tsApi.isIdentifier(e)) {
    if (e.text === "undefined" && !ctx.lookupSlot(scope, "undefined")) return;
    const slot = ctx.lookupSlot(scope, e.text);
    if (!slot) return;
    if (slot.isImported) {
      unresolved.push(`unresolved imported spread "${formatAstSlice(e, ctx.sf)}" in default export config`);
      return;
    }
    if (seenSlots.has(slot.id)) return;
    const nextSeen = new Set(seenSlots);
    nextSeen.add(slot.id);
    for (const v of slot.values) {
      checkConfigSpreadExpr(v.expr, v.scope, ctx, unresolved, nextSeen, depth + 1);
    }
    for (const b of slot.destructuredBindings) {
      checkConfigSpreadExpr(b.baseExpr, b.scope, ctx, unresolved, nextSeen, depth + 1);
    }
    return;
  }
  if (tsApi.isPropertyAccessExpression(e) || tsApi.isElementAccessExpression(e)) {
    let root = e.expression;
    while (root) {
      const unwrapped = unwrapAuditExpr(root);
      if (unwrapped && (tsApi.isPropertyAccessExpression(unwrapped) || tsApi.isElementAccessExpression(unwrapped))) {
        root = unwrapped.expression;
      } else {
        root = unwrapped;
        break;
      }
    }
    if (root) {
      checkConfigSpreadExpr(root, scope, ctx, unresolved, seenSlots, depth + 1);
    }
    return;
  }
  if (tsApi.isCallExpression(e)) {
    const callee = unwrapAuditExpr(e.expression);
    if (
      callee &&
      tsApi.isIdentifier(callee) &&
      (callee.text === "defineConfig" || callee.text === "mergeConfig")
    ) {
      const cSlot = ctx.lookupSlot(scope, callee.text);
      if (cSlot && cSlot.isImported && !isTrustedViteConfigHelperSlot(cSlot)) {
        unresolved.push(`unresolved imported config spread call "${formatAstSlice(e, ctx.sf)}"`);
        return;
      }
      if (cSlot && !isTrustedViteConfigHelperSlot(cSlot)) {
        if (
          !auditLocalCallableReturns(
            cSlot,
            callee,
            ctx,
            unresolved,
            seenSlots,
            depth,
            checkConfigSpreadExpr,
            "config spread",
          )
        ) {
          unresolved.push(`unresolved config spread call "${formatAstSlice(e, ctx.sf)}"`);
          return;
        }
      }
      for (const arg of e.arguments) {
        checkConfigSpreadExpr(
          tsApi.isSpreadElement(arg) ? arg.expression : arg,
          scope,
          ctx,
          unresolved,
          seenSlots,
          depth + 1,
        );
      }
      return;
    }
    if (callee && (tsApi.isArrowFunction(callee) || tsApi.isFunctionExpression(callee))) {
      const fnScope = ctx.nodeToScope.get(callee.body) ?? ctx.nodeToScope.get(callee) ?? scope;
      const returns = collectFunctionReturnExprs(callee, fnScope, ctx);
      if (returns.length === 0) {
        unresolved.push(`unresolved config spread IIFE "${formatAstSlice(e, ctx.sf)}"`);
        return;
      }
      for (const r of returns) {
        checkConfigSpreadExpr(r.expr, r.scope, ctx, unresolved, seenSlots, depth + 1);
      }
      return;
    }
    if (callee && tsApi.isIdentifier(callee)) {
      const cSlot = ctx.lookupSlot(scope, callee.text);
      if (
        cSlot &&
        auditLocalCallableReturns(
          cSlot,
          callee,
          ctx,
          unresolved,
          seenSlots,
          depth,
          checkConfigSpreadExpr,
          "config spread",
        )
      ) {
        return;
      }
    }
    unresolved.push(`unresolved non-local config spread call "${formatAstSlice(e, ctx.sf)}"`);
    return;
  }
  if (tsApi.isObjectLiteralExpression(e)) {
    for (const prop of e.properties) {
      if (tsApi.isSpreadAssignment(prop)) {
        checkConfigSpreadExpr(prop.expression, scope, ctx, unresolved, seenSlots, depth + 1);
      }
    }
    return;
  }
  if (tsApi.isConditionalExpression(e)) {
    checkConfigSpreadExpr(e.whenTrue, scope, ctx, unresolved, seenSlots, depth + 1);
    checkConfigSpreadExpr(e.whenFalse, scope, ctx, unresolved, seenSlots, depth + 1);
    return;
  }
  if (tsApi.isBinaryExpression(e)) {
    const op = e.operatorToken.kind;
    if (
      op === tsApi.SyntaxKind.BarBarToken ||
      op === tsApi.SyntaxKind.QuestionQuestionToken
    ) {
      checkConfigSpreadExpr(e.left, scope, ctx, unresolved, seenSlots, depth + 1);
      checkConfigSpreadExpr(e.right, scope, ctx, unresolved, seenSlots, depth + 1);
    } else if (
      op === tsApi.SyntaxKind.AmpersandAmpersandToken ||
      op === tsApi.SyntaxKind.CommaToken ||
      op === tsApi.SyntaxKind.EqualsToken
    ) {
      checkConfigSpreadExpr(e.right, scope, ctx, unresolved, seenSlots, depth + 1);
    }
  }
}

function auditConfigExportExpr(expr, scope, ctx, unresolved, seenSlots = new Set(), depth = 0) {
  if (depth > 16) {
    unresolved.push(`unresolved deeply nested config export "${formatAstSlice(expr, ctx.sf)}"`);
    return;
  }
  const e = unwrapAuditExpr(expr);
  if (!e) {
    unresolved.push("unresolved empty default config export");
    return;
  }
  if (tsApi.isObjectLiteralExpression(e)) {
    for (const prop of e.properties) {
      if (tsApi.isSpreadAssignment(prop)) {
        checkConfigSpreadExpr(prop.expression, scope, ctx, unresolved, seenSlots, depth + 1);
      }
    }
    return;
  }
  if (tsApi.isIdentifier(e)) {
    const slot = ctx.lookupSlot(scope, e.text);
    if (!slot || slot.isImported || slot.hasUnknownWrite) {
      unresolved.push(`unresolved default config export "${formatAstSlice(e, ctx.sf)}"`);
      return;
    }
    if (seenSlots.has(slot.id)) return;
    const nextSeen = new Set(seenSlots);
    nextSeen.add(slot.id);
    if (slot.values.length === 0 && slot.fnDecls.length === 0) {
      unresolved.push(`unresolved default config export "${formatAstSlice(e, ctx.sf)}"`);
      return;
    }
    for (const v of slot.values) {
      auditConfigExportExpr(v.expr, v.scope, ctx, unresolved, nextSeen, depth + 1);
    }
    for (const fnDecl of slot.fnDecls) {
      const returns = collectFunctionReturnExprs(fnDecl.node, fnDecl.bodyScope, ctx);
      if (returns.length === 0) {
        unresolved.push(`unresolved default config export function "${formatAstSlice(e, ctx.sf)}"`);
      } else {
        for (const r of returns) {
          auditConfigExportExpr(r.expr, r.scope, ctx, unresolved, nextSeen, depth + 1);
        }
      }
    }
    return;
  }
  if (tsApi.isCallExpression(e)) {
    const callee = unwrapAuditExpr(e.expression);
    if (
      callee &&
      tsApi.isIdentifier(callee) &&
      (callee.text === "defineConfig" || callee.text === "mergeConfig")
    ) {
      const cSlot = ctx.lookupSlot(scope, callee.text);
      if (cSlot && cSlot.isImported && !isTrustedViteConfigHelperSlot(cSlot)) {
        unresolved.push(`unresolved imported config helper "${formatAstSlice(e, ctx.sf)}"`);
        return;
      }
      if (cSlot && !isTrustedViteConfigHelperSlot(cSlot)) {
        if (
          !auditLocalCallableReturns(
            cSlot,
            callee,
            ctx,
            unresolved,
            seenSlots,
            depth,
            auditConfigExportExpr,
            "config export",
          )
        ) {
          unresolved.push(`unresolved config export helper "${formatAstSlice(e, ctx.sf)}"`);
        }
      }
      for (const arg of e.arguments) {
        if (tsApi.isSpreadElement(arg)) {
          unresolved.push(
            `unresolved spread argument in config helper "${formatAstSlice(e, ctx.sf)}"`,
          );
        } else {
          auditConfigExportExpr(arg, scope, ctx, unresolved, seenSlots, depth + 1);
        }
      }
      return;
    }
    if (callee && (tsApi.isArrowFunction(callee) || tsApi.isFunctionExpression(callee))) {
      const fnScope = ctx.nodeToScope.get(callee.body) ?? ctx.nodeToScope.get(callee) ?? scope;
      const returns = collectFunctionReturnExprs(callee, fnScope, ctx);
      if (returns.length === 0) {
        unresolved.push(`unresolved config export IIFE "${formatAstSlice(e, ctx.sf)}"`);
        return;
      }
      for (const r of returns) {
        auditConfigExportExpr(r.expr, r.scope, ctx, unresolved, seenSlots, depth + 1);
      }
      return;
    }
    if (callee && tsApi.isIdentifier(callee)) {
      const cSlot = ctx.lookupSlot(scope, callee.text);
      if (
        cSlot &&
        auditLocalCallableReturns(
          cSlot,
          callee,
          ctx,
          unresolved,
          seenSlots,
          depth,
          auditConfigExportExpr,
          "config export",
        )
      ) {
        return;
      }
    }
    unresolved.push(`unresolved config export call "${formatAstSlice(e, ctx.sf)}"`);
    return;
  }
  if (tsApi.isArrowFunction(e) || tsApi.isFunctionExpression(e)) {
    const fnScope = ctx.nodeToScope.get(e.body) ?? ctx.nodeToScope.get(e) ?? scope;
    const returns = collectFunctionReturnExprs(e, fnScope, ctx);
    if (returns.length === 0) {
      unresolved.push(`unresolved config export function "${formatAstSlice(e, ctx.sf)}"`);
      return;
    }
    for (const r of returns) {
      auditConfigExportExpr(r.expr, r.scope, ctx, unresolved, seenSlots, depth + 1);
    }
    return;
  }
  if (tsApi.isConditionalExpression(e)) {
    auditConfigExportExpr(e.whenTrue, scope, ctx, unresolved, seenSlots, depth + 1);
    auditConfigExportExpr(e.whenFalse, scope, ctx, unresolved, seenSlots, depth + 1);
    return;
  }
  if (tsApi.isBinaryExpression(e)) {
    const op = e.operatorToken.kind;
    if (
      op === tsApi.SyntaxKind.BarBarToken ||
      op === tsApi.SyntaxKind.QuestionQuestionToken
    ) {
      auditConfigExportExpr(e.left, scope, ctx, unresolved, seenSlots, depth + 1);
      auditConfigExportExpr(e.right, scope, ctx, unresolved, seenSlots, depth + 1);
      return;
    }
    if (
      op === tsApi.SyntaxKind.AmpersandAmpersandToken ||
      op === tsApi.SyntaxKind.CommaToken ||
      op === tsApi.SyntaxKind.EqualsToken
    ) {
      auditConfigExportExpr(e.right, scope, ctx, unresolved, seenSlots, depth + 1);
      return;
    }
  }
  unresolved.push(`unresolved default config export "${formatAstSlice(e, ctx.sf)}"`);
}

function auditPackValueExpr(expr, scope, ctx, unresolved, seenSlots = new Set(), depth = 0) {
  if (depth > 16) {
    unresolved.push(`unresolved deeply nested pack config "${formatAstSlice(expr, ctx.sf)}"`);
    return;
  }
  const e = unwrapAuditExpr(expr);
  if (!e) {
    unresolved.push("unresolved empty pack config");
    return;
  }
  if (
    e.kind === tsApi.SyntaxKind.NullKeyword ||
    e.kind === tsApi.SyntaxKind.TrueKeyword ||
    e.kind === tsApi.SyntaxKind.FalseKeyword
  ) {
    return;
  }
  if (tsApi.isObjectLiteralExpression(e)) {
    for (const prop of e.properties) {
      if (tsApi.isSpreadAssignment(prop)) {
        auditPackValueExpr(prop.expression, scope, ctx, unresolved, seenSlots, depth + 1);
      }
    }
    return;
  }
  if (tsApi.isArrayLiteralExpression(e)) {
    for (const el of e.elements) {
      if (tsApi.isOmittedExpression(el)) continue;
      auditPackValueExpr(
        tsApi.isSpreadElement(el) ? el.expression : el,
        scope,
        ctx,
        unresolved,
        seenSlots,
        depth + 1,
      );
    }
    return;
  }
  if (tsApi.isIdentifier(e)) {
    if (e.text === "undefined" && !ctx.lookupSlot(scope, "undefined")) return;
    const slot = ctx.lookupSlot(scope, e.text);
    if (!slot || slot.isImported || slot.hasUnknownWrite || slot.values.length === 0) {
      unresolved.push(`unresolved pack config identifier "${formatAstSlice(e, ctx.sf)}"`);
      return;
    }
    if (seenSlots.has(slot.id)) return;
    const nextSeen = new Set(seenSlots);
    nextSeen.add(slot.id);
    for (const v of slot.values) {
      auditPackValueExpr(v.expr, v.scope, ctx, unresolved, nextSeen, depth + 1);
    }
    return;
  }
  if (tsApi.isConditionalExpression(e)) {
    auditPackValueExpr(e.whenTrue, scope, ctx, unresolved, seenSlots, depth + 1);
    auditPackValueExpr(e.whenFalse, scope, ctx, unresolved, seenSlots, depth + 1);
    return;
  }
  if (tsApi.isBinaryExpression(e)) {
    const op = e.operatorToken.kind;
    if (
      op === tsApi.SyntaxKind.BarBarToken ||
      op === tsApi.SyntaxKind.QuestionQuestionToken
    ) {
      auditPackValueExpr(e.left, scope, ctx, unresolved, seenSlots, depth + 1);
      auditPackValueExpr(e.right, scope, ctx, unresolved, seenSlots, depth + 1);
      return;
    }
    if (
      op === tsApi.SyntaxKind.AmpersandAmpersandToken ||
      op === tsApi.SyntaxKind.CommaToken ||
      op === tsApi.SyntaxKind.EqualsToken
    ) {
      auditPackValueExpr(e.right, scope, ctx, unresolved, seenSlots, depth + 1);
      return;
    }
  }
  if (tsApi.isCallExpression(e)) {
    const callee = unwrapAuditExpr(e.expression);
    if (callee && (tsApi.isArrowFunction(callee) || tsApi.isFunctionExpression(callee))) {
      const fnScope = ctx.nodeToScope.get(callee.body) ?? ctx.nodeToScope.get(callee) ?? scope;
      const returns = collectFunctionReturnExprs(callee, fnScope, ctx);
      if (returns.length === 0) {
        unresolved.push(`unresolved pack config IIFE "${formatAstSlice(e, ctx.sf)}"`);
        return;
      }
      for (const r of returns) {
        auditPackValueExpr(r.expr, r.scope, ctx, unresolved, seenSlots, depth + 1);
      }
      return;
    }
    if (callee && tsApi.isIdentifier(callee)) {
      const cSlot = ctx.lookupSlot(scope, callee.text);
      if (
        cSlot &&
        auditLocalCallableReturns(
          cSlot,
          callee,
          ctx,
          unresolved,
          seenSlots,
          depth,
          auditPackValueExpr,
          "pack config",
        )
      ) {
        return;
      }
    }
    unresolved.push(`unresolved pack config call "${formatAstSlice(e, ctx.sf)}"`);
    return;
  }
  unresolved.push(`unresolved pack config expression "${formatAstSlice(e, ctx.sf)}"`);
}

export function scanViteConfigDefineSource(raw, filePath = "<memory>") {
  if (!tsApi) {
    return {
      exists: true,
      path: filePath,
      foundKeys: [],
      unresolved: ["TypeScript compiler API unavailable for Vite define audit"],
    };
  }

  const sf = tsApi.createSourceFile(
    filePath,
    raw,
    tsApi.ScriptTarget.Latest,
    true,
    tsApi.ScriptKind.TS,
  );
  if (sf.parseDiagnostics && sf.parseDiagnostics.length > 0) {
    const firstMsg = tsApi.flattenDiagnosticMessageText(sf.parseDiagnostics[0].messageText, " ");
    return {
      exists: true,
      path: filePath,
      foundKeys: [],
      unresolved: [`TypeScript syntax error in Vite config: ${firstMsg}`],
    };
  }

  const ctx = buildViteAstContext(sf);
  const keys = new Set();
  const unresolved = [];

  function visitRuntime(node) {
    if (!node || isSkippableRuntimeNode(node)) return;
    const scope = ctx.nodeToScope.get(node) ?? ctx.rootScope;

    if (tsApi.isDecorator(node)) {
      unresolved.push(`unresolved runtime decorator "${formatAstSlice(node, ctx.sf)}"`);
    } else if (tsApi.isWithStatement(node)) {
      unresolved.push(`unresolved "with" statement "${formatAstSlice(node, ctx.sf)}"`);
    } else if (isDynamicImportCall(node)) {
      unresolved.push(`unresolved dynamic import "${formatAstSlice(node, ctx.sf)}"`);
    }
    if (tsApi.isExportAssignment(node)) {
      if (hasRawDeclareModifier(node)) {
        unresolved.push(`unresolved declare export assignment "${formatAstSlice(node, ctx.sf)}"`);
      }
      if (node.isExportEquals) {
        unresolved.push(`unresolved export= assignment "${formatAstSlice(node, ctx.sf)}"`);
      } else {
        auditConfigExportExpr(node.expression, scope, ctx, unresolved);
      }
    }
    if (tsApi.isParameter(node) && hasRawDeclareModifier(node)) {
      unresolved.push(`unresolved declare parameter "${formatAstSlice(node, ctx.sf)}"`);
    }
    if (
      node.parent &&
      tsApi.isObjectLiteralExpression(node.parent) &&
      hasRawDeclareModifier(node)
    ) {
      unresolved.push(`unresolved declare object-literal member "${formatAstSlice(node, ctx.sf)}"`);
    }
    if (
      tsApi.isClassDeclaration(node) ||
      tsApi.isClassExpression(node) ||
      tsApi.isSourceFile(node) ||
      tsApi.isBlock(node) ||
      tsApi.isModuleBlock(node) ||
      tsApi.isCaseClause(node) ||
      tsApi.isDefaultClause(node)
    ) {
      tsApi.forEachChild(node, (child) => {
        const isDeclareStaticBlock =
          tsApi.isClassStaticBlockDeclaration(child) && hasRawDeclareModifier(child);
        if (!hasDeclareModifier(child) && !isDeclareStaticBlock) return;
        if (tsApi.canHaveDecorators(child) && tsApi.getDecorators(child)?.length) {
          unresolved.push(
            `unresolved decorator on declare member "${formatAstSlice(child, ctx.sf)}"`,
          );
        }
        if (
          isDeclareStaticBlock ||
          ((tsApi.isGetAccessorDeclaration(child) ||
            tsApi.isSetAccessorDeclaration(child) ||
            tsApi.isMethodDeclaration(child) ||
            tsApi.isConstructorDeclaration(child) ||
            tsApi.isFunctionDeclaration(child)) &&
            child.body)
        ) {
          unresolved.push(
            `unresolved declare member with runtime body "${formatAstSlice(child, ctx.sf)}"`,
          );
        }
      });
    }

    if (
      tsApi.isPropertyAssignment(node) &&
      node.parent &&
      tsApi.isObjectLiteralExpression(node.parent) &&
      !isAssignmentTargetPattern(node.parent)
    ) {
      const info = resolvePropertyNameInfoAst(node.name, scope, ctx);
      if (
        tsApi.isComputedPropertyName(node.name) &&
        (!info.complete || info.keys.length === 0) &&
        !ctx.auditedDefineObjectNodes.has(node.parent)
      ) {
        unresolved.push(
          `unresolved computed property key [${formatAstSlice(node.name.expression, ctx.sf)}]`,
        );
      }
      if (info.keys.includes("define")) {
        ctx.auditedDefineValueNodes.add(node.initializer);
        extractKeysFromDefineAst(node.initializer, scope, ctx, keys, new Set(), unresolved);
      }
      if (info.keys.includes("pack") && !ctx.auditedDefineObjectNodes.has(node.parent)) {
        auditPackValueExpr(node.initializer, scope, ctx, unresolved);
      }
    } else if (
      tsApi.isShorthandPropertyAssignment(node) &&
      node.parent &&
      tsApi.isObjectLiteralExpression(node.parent) &&
      !isAssignmentTargetPattern(node.parent)
    ) {
      if (node.name.text === "define") {
        ctx.auditedDefineValueNodes.add(node.name);
        extractKeysFromDefineAst(node.name, scope, ctx, keys, new Set(), unresolved);
      } else if (node.name.text === "pack" && !ctx.auditedDefineObjectNodes.has(node.parent)) {
        auditPackValueExpr(node.name, scope, ctx, unresolved);
      }
    } else if (
      tsApi.isBinaryExpression(node) &&
      (node.operatorToken.kind === tsApi.SyntaxKind.EqualsToken ||
        node.operatorToken.kind === tsApi.SyntaxKind.QuestionQuestionEqualsToken ||
        node.operatorToken.kind === tsApi.SyntaxKind.BarBarEqualsToken)
    ) {
      const lhs = unwrapTsExpr(node.left);
      if (lhs && (tsApi.isPropertyAccessExpression(lhs) || tsApi.isElementAccessExpression(lhs))) {
        const isPackProp = tsApi.isPropertyAccessExpression(lhs)
          ? tsApi.isIdentifier(lhs.name) && lhs.name.text === "pack"
          : Boolean(
              lhs.argumentExpression &&
                resolveStaticStringKeysAst(
                  lhs.argumentExpression,
                  ctx.nodeToScope.get(lhs.argumentExpression) ?? scope,
                  ctx,
                ).keys.includes("pack"),
            );
        if (isPackProp) {
          auditPackValueExpr(node.right, scope, ctx, unresolved);
        }
      }
    } else if (
      tsApi.isPropertyDeclaration(node) &&
      !hasDeclareModifier(node) &&
      node.initializer &&
      node.parent &&
      (tsApi.isClassDeclaration(node.parent) || tsApi.isClassExpression(node.parent))
    ) {
      const info = resolvePropertyNameInfoAst(node.name, scope, ctx);
      if (
        tsApi.isComputedPropertyName(node.name) &&
        (!info.complete || info.keys.length === 0) &&
        !ctx.auditedDefineObjectNodes.has(node.parent)
      ) {
        unresolved.push(
          `unresolved computed property key [${formatAstSlice(node.name.expression, ctx.sf)}]`,
        );
      }
      if (info.keys.includes("define")) {
        ctx.auditedDefineValueNodes.add(node.initializer);
        extractKeysFromDefineAst(node.initializer, scope, ctx, keys, new Set(), unresolved);
      }
    } else if (
      tsApi.isGetAccessorDeclaration(node) &&
      (!hasDeclareModifier(node) || tsApi.isObjectLiteralExpression(node.parent)) &&
      node.body &&
      node.parent &&
      (tsApi.isObjectLiteralExpression(node.parent) ||
        tsApi.isClassDeclaration(node.parent) ||
        tsApi.isClassExpression(node.parent))
    ) {
      const ownerScope = ctx.nodeToScope.get(node.parent) ?? scope;
      const info = resolvePropertyNameInfoAst(node.name, ownerScope, ctx);
      if (
        tsApi.isComputedPropertyName(node.name) &&
        (!info.complete || info.keys.length === 0) &&
        !ctx.auditedDefineObjectNodes.has(node.parent)
      ) {
        unresolved.push(
          `unresolved computed property key [${formatAstSlice(node.name.expression, ctx.sf)}]`,
        );
      }
      if (info.keys.includes("define")) {
        const bodyScope = ctx.nodeToScope.get(node.body) ?? scope;
        extractKeysFromFunctionBodyAst(node, bodyScope, ctx, keys, new Set(), unresolved, {
          markReturnNodesAsDefineValues: true,
        });
      }
    } else if (
      tsApi.isSetAccessorDeclaration(node) &&
      (!hasDeclareModifier(node) || tsApi.isObjectLiteralExpression(node.parent)) &&
      node.parent &&
      (tsApi.isObjectLiteralExpression(node.parent) ||
        tsApi.isClassDeclaration(node.parent) ||
        tsApi.isClassExpression(node.parent))
    ) {
      const ownerScope = ctx.nodeToScope.get(node.parent) ?? scope;
      const info = resolvePropertyNameInfoAst(node.name, ownerScope, ctx);
      if (
        tsApi.isComputedPropertyName(node.name) &&
        (!info.complete || info.keys.length === 0) &&
        !ctx.auditedDefineObjectNodes.has(node.parent)
      ) {
        unresolved.push(
          `unresolved computed property key [${formatAstSlice(node.name.expression, ctx.sf)}]`,
        );
      }
      if (info.keys.includes("define")) {
        unresolved.push('unresolved "set define(...)" accessor may mutate define');
      }
    } else if (
      tsApi.isParameter(node) &&
      node.parent &&
      tsApi.isConstructorDeclaration(node.parent) &&
      node.parent.body &&
      hasParamPropertyModifier(node) &&
      tsApi.isIdentifier(node.name) &&
      node.name.text === "define"
    ) {
      if (node.initializer) {
        ctx.auditedDefineValueNodes.add(node.initializer);
        extractKeysFromDefineAst(node.initializer, scope, ctx, keys, new Set(), unresolved);
      } else {
        unresolved.push('constructor parameter property "define" has no static initializer');
      }
    }

    forEachRuntimeChild(node, visitRuntime);
  }

  visitRuntime(sf);
  for (const { spec, scope } of ctx.localDefaultExportSpecs) {
    auditConfigExportExpr(spec.propertyName ?? spec.name, scope, ctx, unresolved);
  }
  auditTrackedDefineParamPropClasses(ctx, keys, unresolved);

  function inspectJsonForDefine(val, depth, node) {
    if (depth > 32) {
      unresolved.push(
        `unresolved deeply nested JSON.parse literal "${formatAstSlice(node, ctx.sf)}"`,
      );
      return;
    }
    if (!val || typeof val !== "object") return;
    if (Array.isArray(val)) {
      for (const item of val) inspectJsonForDefine(item, depth + 1, node);
      return;
    }
    if (Object.hasOwn(val, "define") || Object.hasOwn(val, "__proto__")) {
      unresolved.push(
        `unresolved "define" property in JSON.parse literal "${formatAstSlice(node, ctx.sf)}"`,
      );
      if (
        Object.hasOwn(val, "define") &&
        val.define &&
        typeof val.define === "object" &&
        !Array.isArray(val.define)
      ) {
        for (const k of Object.keys(val.define)) {
          if (T3CODE_DEFINE_KEY_RE.test(k)) keys.add(k);
        }
      }
    }
    for (const childVal of Object.values(val)) {
      inspectJsonForDefine(childVal, depth + 1, node);
    }
  }

  for (const item of ctx.pendingJsonParseChecks) {
    const res = resolveStaticStringKeysAst(item.arg0, item.scope, ctx);
    if (!res.complete || res.keys.length === 0) {
      unresolved.push(`unresolved dynamic JSON.parse input "${formatAstSlice(item.node, ctx.sf)}"`);
      continue;
    }
    for (const str of res.keys) {
      let parsed;
      try {
        parsed = JSON.parse(str);
      } catch {
        unresolved.push(`unresolved invalid JSON.parse literal "${formatAstSlice(item.node, ctx.sf)}"`);
        continue;
      }
      inspectJsonForDefine(parsed, 0, item.node);
    }
  }

  for (const write of ctx.directDefineWrites) {
    if (write.kind === "expr") {
      ctx.auditedDefineValueNodes.add(write.expr);
      extractKeysFromDefineAst(write.expr, write.scope, ctx, keys, new Set(), unresolved);
    } else if (write.kind === "descriptor") {
      auditDescriptorObjectAsDefine(write.descExpr, write.scope, ctx, keys, new Set(), unresolved);
    } else if (write.kind === "defineProperties") {
      extractKeysFromDefinePropertiesAst(
        write.propsExpr,
        write.scope,
        ctx,
        keys,
        new Set(),
        unresolved,
      );
    } else if (write.kind === "definePropertiesForDefineKey") {
      auditDefinePropertiesForDefineKey(
        write.propsExpr,
        write.scope,
        ctx,
        keys,
        new Set(),
        unresolved,
      );
    } else {
      auditPropWrite(write, ctx, keys, unresolved);
    }
  }

  const auditedPropWrites = new Set();
  const auditedAssignCalls = new Set();
  for (const slot of ctx.defineNamedVars) {
    const hasObjLiteral = slot.values.some((v) => exprUnwrapsToObjectLiteral(v.expr));
    const slotUnresolved = hasObjLiteral ? unresolved : null;
    if (slot.hasUnknownWrite && slotUnresolved) {
      slotUnresolved.push(`unresolved define identifier "${slot.name}"`);
    }
    auditDefineSlotContents(slot, ctx, keys, new Set([slot.id]), slotUnresolved, {
      auditedPropWrites,
      auditedAssignCalls,
    });
  }

  auditDefineReachabilityAndEscapes(ctx, keys, unresolved, {
    auditedPropWrites,
    auditedAssignCalls,
  });

  return {
    exists: true,
    path: filePath,
    foundKeys: [...keys].sort(),
    unresolved: [...new Set(unresolved)],
  };
}

function scanViteConfigDefineKeys(filePath) {
  if (!fs.existsSync(filePath)) {
    return { exists: false, path: filePath, foundKeys: [], unresolved: [] };
  }
  const raw = fs.readFileSync(filePath, "utf8");
  return scanViteConfigDefineSource(raw, filePath);
}

/**
 * Inspect `apps/server/vite.config.ts` and/or `apps/desktop/vite.config.ts`
 * for unrecognized `__T3CODE_*__` define keys or unresolved dynamic/spread defines.
 * Fails closed on unknown keys or unresolved expressions.
 */
export function checkViteConfigDefineDrift(worktreeDir, { target = "all" } = {}) {
  const rootDir = path.resolve(worktreeDir);
  const errors = [];
  const warnings = [];
  const report = {
    ok: true,
    worktreeDir: rootDir,
    server: null,
    desktop: null,
    errors,
    warnings,
  };

  if (target === "all" || target === "server") {
    const serverVitePath = path.join(rootDir, "apps", "server", "vite.config.ts");
    const scan = scanViteConfigDefineKeys(serverVitePath);
    if (!scan.exists) {
      errors.push(`Missing ${serverVitePath}`);
      report.server = {
        ...scan,
        unknownKeys: [],
        missingKeys: [...KNOWN_SERVER_DEFINE_KEYS].sort(),
        missingSourceKeys: [],
      };
    } else {
      const unknownKeys = scan.foundKeys.filter(
        (k) => !KNOWN_SERVER_DEFINE_KEYS.has(k) && !KNOWN_SERVER_SOURCE_DEFINE_KEYS.has(k),
      );
      const missingKeys = [...KNOWN_SERVER_DEFINE_KEYS].filter((k) => !scan.foundKeys.includes(k)).sort();
      const presentSourceKeys = [...KNOWN_SERVER_SOURCE_DEFINE_KEYS].filter((k) =>
        scan.foundKeys.includes(k),
      );
      const missingSourceKeys =
        presentSourceKeys.length > 0
          ? [...KNOWN_SERVER_SOURCE_DEFINE_KEYS]
              .filter((k) => !scan.foundKeys.includes(k))
              .sort()
          : [];
      report.server = { ...scan, unknownKeys, missingKeys, missingSourceKeys };
      if (scan.foundKeys.length === 0) {
        errors.push(`No __T3CODE_*__ define keys found in ${serverVitePath} (possible config refactor)`);
      }
      if (unknownKeys.length > 0) {
        errors.push(
          `Unrecognized build-time define key(s) in apps/server/vite.config.ts: ${unknownKeys.join(", ")}. Update extract-build-config.mjs and build-server.mjs.`,
        );
      }
      if (scan.unresolved.length > 0) {
        errors.push(
          `Unresolved dynamic/spread define expression(s) in apps/server/vite.config.ts: ${scan.unresolved.join("; ")}. Update extract-build-config.mjs to statically audit these defines.`,
        );
      }
      if (missingKeys.length > 0) {
        warnings.push(`Known define key(s) no longer present in apps/server/vite.config.ts: ${missingKeys.join(", ")}`);
      }
      if (missingSourceKeys.length > 0) {
        warnings.push(
          `Known source define key(s) partially missing in apps/server/vite.config.ts: ${missingSourceKeys.join(", ")}`,
        );
      }
    }
  }

  if (target === "all" || target === "desktop") {
    const desktopVitePath = path.join(rootDir, "apps", "desktop", "vite.config.ts");
    const scan = scanViteConfigDefineKeys(desktopVitePath);
    if (!scan.exists) {
      errors.push(`Missing ${desktopVitePath}`);
      report.desktop = { ...scan, unknownKeys: [], missingKeys: [...KNOWN_DESKTOP_DEFINE_KEYS].sort() };
    } else {
      const unknownKeys = scan.foundKeys.filter((k) => !KNOWN_DESKTOP_DEFINE_KEYS.has(k));
      const missingKeys = [...KNOWN_DESKTOP_DEFINE_KEYS].filter((k) => !scan.foundKeys.includes(k)).sort();
      report.desktop = { ...scan, unknownKeys, missingKeys };
      if (scan.foundKeys.length === 0) {
        errors.push(`No __T3CODE_*__ define keys found in ${desktopVitePath} (possible config refactor)`);
      }
      if (unknownKeys.length > 0) {
        errors.push(
          `Unrecognized build-time define key(s) in apps/desktop/vite.config.ts: ${unknownKeys.join(", ")}. Update extract-build-config.mjs and build-desktop-main.mjs.`,
        );
      }
      if (scan.unresolved.length > 0) {
        errors.push(
          `Unresolved dynamic/spread define expression(s) in apps/desktop/vite.config.ts: ${scan.unresolved.join("; ")}. Update extract-build-config.mjs to statically audit these defines.`,
        );
      }
      if (missingKeys.length > 0) {
        warnings.push(`Known define key(s) no longer present in apps/desktop/vite.config.ts: ${missingKeys.join(", ")}`);
      }
    }
  }

  report.ok = errors.length === 0;
  return report;
}

export function assertNoViteConfigDefineDrift(worktreeDir, opts) {
  const report = checkViteConfigDefineDrift(worktreeDir, opts);
  if (!report.ok) {
    throw new Error(report.errors.join("\n"));
  }
  return report;
}

/**
 * Extract relative ESM `.mjs`/`.js`/`.cjs` chunk specifiers from real JS syntax tokens
 * (`import ... from`, `import "..."`, `import("...")`, `export { ... } from`,
 * `export * from`, `export * as ns from`), stripping `?query`/`#hash` suffixes and
 * strictly ignoring comments, plain string literals (e.g. `'import "./footer.js"'`),
 * template text, and regex literals.
 */
export function extractRelativeChunkImports(source) {
  const imports = new Set();
  if (!source.includes("./") && !source.includes("../")) return [];

  const maybeAdd = (type, value, quote) => {
    const spec = decodeTokenString(type, value, quote);
    if (!spec || (!spec.startsWith("./") && !spec.startsWith("../"))) return;
    const cleanSpec = stripSpecifierQueryHash(spec);
    if (SERVER_BUNDLE_FILE_RE.test(cleanSpec)) {
      imports.add(cleanSpec);
    }
  };

  let prevType = null;
  let prevVal = "";
  let prevPrevType = null;
  let prevPrevVal = "";
  // Track `import(` waiting for its first argument token (supporting wrapping parens like `import((("./a.mjs")))`)
  let expectDynImportArg = false;
  let dynImportWrapParens = 0;
  let dynImportSpec = null;

  scanJsTokens(source, (type, value, _start, _end, quote) => {
    if (dynImportSpec !== null) {
      if (dynImportWrapParens > 0) {
        if (type === "punct" && value === ")") {
          dynImportWrapParens -= 1;
        } else {
          dynImportSpec = null;
          dynImportWrapParens = 0;
        }
      } else {
        // Only accept static `import("./chunk.mjs")`, `import(("./chunk.mjs"))`,
        // or `import(("./chunk.mjs"), { ... })` (reject concatenations like `import("./" + x)`,
        // `import(("./" + x))`, or `import(("./a.mjs") + x)`).
        if (type === "punct" && (value === ")" || value === ",")) {
          maybeAdd(dynImportSpec.type, dynImportSpec.value, dynImportSpec.quote);
        }
        dynImportSpec = null;
      }
    }

    if (expectDynImportArg) {
      if (type === "punct" && value === "(") {
        dynImportWrapParens += 1;
      } else {
        expectDynImportArg = false;
        if (type === "string" || type === "template_no_sub") {
          dynImportSpec = { type, value, quote };
        } else {
          dynImportWrapParens = 0;
        }
      }
    } else if (type === "punct" && value === "(") {
      // `import(...)` where `import` is NOT a property access (`obj.import(...)`)
      if (
        prevType === "ident" &&
        prevVal === "import" &&
        !(prevPrevType === "punct" && (prevPrevVal === "." || prevPrevVal === "?."))
      ) {
        expectDynImportArg = true;
        dynImportWrapParens = 0;
      }
    } else if (type === "string") {
      // `... from "./chunk.mjs"` (covers `import ... from`, `export { ... } from`, `export * from`, `export * as ns from`)
      if (
        prevType === "ident" &&
        prevVal === "from" &&
        !(prevPrevType === "punct" && (prevPrevVal === "." || prevPrevVal === "?."))
      ) {
        maybeAdd(type, value, quote);
      } else if (
        // Side-effect `import "./chunk.mjs"` (NOT property access `obj.import`)
        prevType === "ident" &&
        prevVal === "import" &&
        !(prevPrevType === "punct" && (prevPrevVal === "." || prevPrevVal === "?."))
      ) {
        maybeAdd(type, value, quote);
      }
    }

    prevPrevType = prevType;
    prevPrevVal = prevVal;
    prevType = type;
    prevVal = value;
    return true;
  });

  return [...imports].sort();
}

/**
 * Verify the full transitive relative ESM `.mjs`/`.js`/`.cjs` import/export graph across ALL
 * chunks under `rootPrefix` (default `apps/server/dist`).
 */
export function verifyServerDistImportGraph(chunks, { rootPrefix = "apps/server/dist" } = {}) {
  const normalizedRoot = rootPrefix.replace(/\/+$/, "");
  const allowedPrefix = `${normalizedRoot}/`;
  const knownFiles = new Set(chunks.map((c) => c.relPath));
  const broken = [];

  for (const chunk of chunks) {
    for (const spec of extractRelativeChunkImports(chunk.text)) {
      const cleanSpec = stripSpecifierQueryHash(spec);
      const targetRel = resolveChunkRelPath(chunk.relPath, cleanSpec);
      if (!targetRel.startsWith(allowedPrefix) || !knownFiles.has(targetRel)) {
        const displayFrom = chunk.relPath.startsWith(allowedPrefix)
          ? chunk.relPath.slice(allowedPrefix.length)
          : chunk.relPath;
        broken.push(`${displayFrom} -> ${cleanSpec}`);
      }
    }
  }
  return broken;
}

/**
 * Post-build round-trip parity verification of a freshly built `apps/server/dist`
 * directory against the expected official build config.
 */
export function verifyBuiltServerDist(
  serverDistDir,
  expectedConfig,
  { origEntrypoints = null } = {},
) {
  const rootDir = path.resolve(serverDistDir);
  const requiredEntries =
    Array.isArray(origEntrypoints) && origEntrypoints.length > 0
      ? [...new Set(["bin.mjs", ...origEntrypoints])]
      : ["bin.mjs", "claude-history-worker.mjs"];

  // 1. Check required unhashed entrypoints exist & are non-empty
  for (const entryName of requiredEntries) {
    const entryPath = path.join(rootDir, entryName);
    if (!fs.existsSync(entryPath) || !fs.statSync(entryPath).isFile() || fs.statSync(entryPath).size === 0) {
      throw new Error(`Expected non-empty server entrypoint ${entryPath} after build`);
    }
  }

  // 2. Scan all built chunks for leaked defines & verify full transitive ESM import/export graph
  const files = collectServerBundleFilesFromDir(rootDir);
  if (files.length === 0) {
    throw new Error(`No server bundle files found in ${rootDir}`);
  }
  const chunks = files.map(({ relPath, absPath }) => ({
    relPath,
    absPath,
    text: fs.readFileSync(absPath, "utf8"),
  }));

  const leakedDefines = [];
  for (const chunk of chunks) {
    const matches = chunk.text.match(UNRESOLVED_DEFINE_RE);
    if (matches) {
      leakedDefines.push(`${chunk.relPath}: ${[...new Set(matches)].join(", ")}`);
    }
  }
  if (leakedDefines.length > 0) {
    throw new Error(`Unresolved __T3CODE_*__ define literal(s) in built server dist:\n${leakedDefines.join("\n")}`);
  }

  // 3. Verify full transitive relative `.mjs` import/export graph across ALL chunks in serverDistDir
  const missingImports = verifyServerDistImportGraph(chunks, { rootPrefix: "apps/server/dist" });
  if (missingImports.length > 0) {
    throw new Error(`Broken relative chunk import(s) in built server dist: ${missingImports.join(", ")}`);
  }

  // 4. Re-extract build config from freshly built dist and assert exact parity
  const builtConfig = extractBuildConfigFromServerChunks(
    chunks.map(({ relPath, text }) => ({ relPath, text })),
  );

  const checks = [
    ["relayUrl", builtConfig.relayUrl, expectedConfig.relayUrl],
    ["clerkPublishableKey", builtConfig.clerkPublishableKey, expectedConfig.clerkPublishableKey],
    ["clerkCliOAuthClientId", builtConfig.clerkCliOAuthClientId, expectedConfig.clerkCliOAuthClientId],
    ["otlpTracesUrl", builtConfig.otlpTracesUrl, expectedConfig.otlpTracesUrl ?? ""],
    ["otlpTracesDataset", builtConfig.otlpTracesDataset, expectedConfig.otlpTracesDataset ?? ""],
    ["otlpTracesToken", builtConfig.otlpTracesToken, expectedConfig.otlpTracesToken ?? ""],
  ];
  const mismatches = [];
  for (const [field, actual, expected] of checks) {
    if (actual !== expected) {
      if (field === "otlpTracesToken") {
        mismatches.push(
          `otlpTracesToken mismatch (built len=${actual.length}, expected len=${expected.length})`,
        );
      } else {
        mismatches.push(`${field} mismatch (built=${JSON.stringify(actual)}, expected=${JSON.stringify(expected)})`);
      }
    }
  }
  if (expectedConfig.telemetryChannel) {
    if (!builtConfig.telemetryChannel) {
      mismatches.push(
        `telemetryChannel missing (could not extract from built dist; expected=${expectedConfig.telemetryChannel})`,
      );
    } else if (builtConfig.telemetryChannel !== expectedConfig.telemetryChannel) {
      mismatches.push(
        `telemetryChannel mismatch (built=${builtConfig.telemetryChannel}, expected=${expectedConfig.telemetryChannel})`,
      );
    }
  }
  if (expectedConfig.buildChannel) {
    if (!builtConfig.buildChannel) {
      mismatches.push(
        `buildChannel missing (could not extract from built dist; expected=${expectedConfig.buildChannel})`,
      );
    } else if (builtConfig.buildChannel !== expectedConfig.buildChannel) {
      mismatches.push(
        `buildChannel mismatch (built=${builtConfig.buildChannel}, expected=${expectedConfig.buildChannel})`,
      );
    }
  }
  if (mismatches.length > 0) {
    throw new Error(`Post-build server dist config verification failed:\n  - ${mismatches.join("\n  - ")}`);
  }

  // 5. Verify embedded APP_VERSION if expected
  if (expectedConfig.appVersion) {
    const escapedVer = escapeRegExp(expectedConfig.appVersion);
    const verRe = new RegExp(`(?:["'\`]?version["'\`]?)\\s*:\\s*[\`'"]${escapedVer}[\`'"]`);
    const hasVersion = chunks.some((c) => verRe.test(c.text));
    if (!hasVersion) {
      throw new Error(
        `Built server dist is missing expected embedded APP_VERSION "${expectedConfig.appVersion}"`,
      );
    }
  }

  return {
    ok: true,
    verifiedEntrypoints: requiredEntries,
    serverChunkCount: chunks.length,
    builtConfig: redactBuildConfig(builtConfig),
  };
}

async function runCli(argv) {
  const args = argv.slice(2);
  if (args.length === 0 || args.includes("-h") || args.includes("--help")) {
    console.error(
      "Usage:\n" +
        "  node extract-build-config.mjs --check <official-app.asar> [worktree-dir]\n" +
        "  node extract-build-config.mjs --verify-dist <official-app.asar> <server-dist-dir>",
    );
    return 2;
  }

  if (args[0] === "--check") {
    const [, asarPath, worktreeDir] = args;
    if (!asarPath) {
      console.error("Usage: node extract-build-config.mjs --check <official-app.asar> [worktree-dir]");
      return 2;
    }
    try {
      const config = await extractBuildConfigFromAsar(asarPath, { worktreeDir });
      const defineDrift = worktreeDir ? checkViteConfigDefineDrift(worktreeDir) : null;
      const ok = !defineDrift || defineDrift.ok;
      const payload = {
        ok,
        config: redactBuildConfig(config),
        ...(defineDrift ? { defineDrift } : {}),
      };
      console.log(JSON.stringify(payload, null, 2));
      return ok ? 0 : 1;
    } catch (err) {
      console.log(
        JSON.stringify(
          {
            ok: false,
            error: String(err?.message ?? err),
          },
          null,
          2,
        ),
      );
      return 1;
    }
  }

  if (args[0] === "--verify-dist") {
    const [, asarPath, distDir] = args;
    if (!asarPath || !distDir) {
      console.error(
        "Usage: node extract-build-config.mjs --verify-dist <official-app.asar> <server-dist-dir>",
      );
      return 2;
    }
    try {
      const expected = await extractBuildConfigFromAsar(asarPath);
      const verification = verifyBuiltServerDist(distDir, expected, {
        origEntrypoints: expected.serverEntrypoints,
      });
      console.log(JSON.stringify(verification, null, 2));
      return 0;
    } catch (err) {
      console.log(
        JSON.stringify(
          {
            ok: false,
            error: String(err?.message ?? err),
          },
          null,
          2,
        ),
      );
      return 1;
    }
  }

  console.error(`Unknown option: ${args[0]}`);
  return 2;
}

function isDirectInvocation() {
  if (!process.argv[1]) return false;
  try {
    return fs.realpathSync(process.argv[1]) === fs.realpathSync(fileURLToPath(import.meta.url));
  } catch {
    return path.resolve(process.argv[1]) === path.resolve(fileURLToPath(import.meta.url));
  }
}

if (isDirectInvocation()) {
  process.exit(await runCli(process.argv));
}
