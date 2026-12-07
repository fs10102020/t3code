// hermes-self-improvement — OpenCode V2 plugin (V1-compatible via server()).
// Brings Hermes Agent's frozen session-start bounded memory, skill usage telemetry,
// and cadenced post-turn self-improvement review loop to OpenCode (standalone + T3 Code).
import { spawnSync } from "node:child_process";

const CORE_SCRIPT =
  "/home/frontstreet/.gemini/config/plugins/hermes-self-improvement/scripts/self_improvement_core.py";
const SKILL_PATH_RE = /\/skills\/([a-z0-9][a-z0-9_-]*)\/SKILL\.md/g;
const SKILLS_WRITE_RE =
  /\/(?:config|plugins\/[^/]+|\.agents|\.claude|\.hermes|\.config\/opencode)\/skills\/[a-z0-9][a-z0-9_-]*\//;
const DELEGATE_WAKEUP_RE =
  /Delegated task\s+(\S+).*?\[(completed|failed|cancelled|canceled|interrupted)\]/gi;
const PR_WATCH_STOPPED_RE = /T3 Code stopped watching pull request\s+#(\d+)\s+\(([^)]+)\)/gi;
const PR_URL_RE = /https?:\/\/[^/\s]+\/([^/\s]+\/[^/\s]+)\/(?:pull|merge_requests)\/(\d+)/i;
const ACTIVE_DELEGATE_STATUSES = new Set(["starting", "running", "queued", "pending"]);
const ACTIVE_DELEGATE_WORK_STATES = new Set(["working", "waiting_for_children"]);
const TERMINAL_DELEGATE_STATUSES = new Set([
  "completed",
  "failed",
  "cancelled",
  "canceled",
  "interrupted",
]);
const BOOKKEEPING_TOOLS = new Set(["todowrite", "todoread", "question", "update_steps"]);
const REVIEW_SOURCE = "hermes-self-improvement";

const frozenMemoryBySession = new Map();
const sessions = new Map();

function getSessionState(sessionID) {
  let st = sessions.get(sessionID);
  if (!st) {
    st = {
      step: 0,
      userTurns: 0,
      toolIters: 0,
      loadedSkills: new Set(),
      pendingDelegates: new Set(),
      pendingPrWatches: new Set(),
      pendingReview: false,
    };
    sessions.set(sessionID, st);
    if (sessions.size > 200) {
      const oldest = sessions.keys().next().value;
      if (oldest) sessions.delete(oldest);
    }
  }
  return st;
}

function parseJsonObject(value) {
  if (value && typeof value === "object" && !Array.isArray(value)) {
    return value;
  }
  if (typeof value !== "string") return null;
  const trimmed = value.trim();
  if (!trimmed.includes("{")) return null;
  try {
    const direct = JSON.parse(trimmed);
    if (direct && typeof direct === "object" && !Array.isArray(direct)) return direct;
  } catch {}
  const start = trimmed.indexOf("{");
  const end = trimmed.lastIndexOf("}");
  if (start !== -1 && end > start) {
    try {
      const slice = JSON.parse(trimmed.slice(start, end + 1));
      if (slice && typeof slice === "object" && !Array.isArray(slice)) return slice;
    } catch {}
  }
  return null;
}

function normalizePrUrl(url) {
  const cleaned = String(url || "").trim().replace(/^"|"$/g, "");
  const m = PR_URL_RE.exec(cleaned);
  return m ? `${m[1].toLowerCase()}#${m[2]}` : cleaned;
}

function prWatchKey(args, parsed) {
  for (const src of [parsed, args]) {
    if (!src || typeof src !== "object") continue;
    if (typeof src.url === "string" && src.url.trim()) return normalizePrUrl(src.url);
    if (typeof src.repository === "string" && src.repository.trim() && src.number != null) {
      return `${src.repository.trim().toLowerCase()}#${String(src.number).trim()}`;
    }
  }
  return "__watch__";
}

function updatePendingFromTool(st, toolName, input, output) {
  let effective = String(toolName || "").toLowerCase();
  let args = input && typeof input === "object" ? input : {};
  if (effective.endsWith("tool_call")) {
    const innerName = String(args.name || "").trim().toLowerCase();
    if (innerName) {
      effective = innerName;
      const innerArgs = parseJsonObject(args.arguments);
      if (innerArgs) args = innerArgs;
    }
  }

  let parsed = parseJsonObject(output);
  if (!parsed && output && typeof output === "object") {
    parsed =
      parseJsonObject(output.structuredContent) ||
      parseJsonObject(output.output) ||
      parseJsonObject(output.text) ||
      parseJsonObject(extractStrings(output).join("\n"));
  }

  if (effective.endsWith("delegate_task")) {
    const tid = typeof parsed?.taskId === "string" ? parsed.taskId.trim() : "";
    if (tid) {
      const status = String(parsed.status || "").toLowerCase();
      const workState = String(parsed.workState || "").toLowerCase();
      if (TERMINAL_DELEGATE_STATUSES.has(status) || workState === "result_available") {
        st.pendingDelegates.delete(tid);
      } else if (
        ACTIVE_DELEGATE_STATUSES.has(status) ||
        ACTIVE_DELEGATE_WORK_STATES.has(workState) ||
        (!status && !workState && String(args.mode || "async").toLowerCase() !== "wait")
      ) {
        st.pendingDelegates.add(tid);
      }
    }
  } else if (effective.endsWith("task_cancel")) {
    const tid = String(args.taskId || "").trim();
    if (tid) st.pendingDelegates.delete(tid);
  } else if (effective.endsWith("task_status")) {
    const tid = typeof parsed?.taskId === "string" ? parsed.taskId.trim() : "";
    const status = String(parsed?.status || "").toLowerCase();
    const workState = String(parsed?.workState || "").toLowerCase();
    if (tid && (TERMINAL_DELEGATE_STATUSES.has(status) || workState === "result_available")) {
      st.pendingDelegates.delete(tid);
    }
  } else if (effective.endsWith("unwatch_pull_request")) {
    st.pendingPrWatches.delete(prWatchKey(args, parsed));
    st.pendingPrWatches.delete("__watch__");
  } else if (effective.endsWith("watch_pull_request")) {
    if (!(parsed && (parsed.watching === false || parsed.error))) {
      st.pendingPrWatches.add(prWatchKey(args, parsed));
    }
  }
}

function clearPendingFromText(st, text) {
  if (!text) return;
  if (st.pendingDelegates.size > 0) {
    DELEGATE_WAKEUP_RE.lastIndex = 0;
    let m;
    while ((m = DELEGATE_WAKEUP_RE.exec(text)) !== null) {
      st.pendingDelegates.delete(m[1]);
    }
  }
  if (st.pendingPrWatches.size > 0) {
    PR_WATCH_STOPPED_RE.lastIndex = 0;
    let m;
    while ((m = PR_WATCH_STOPPED_RE.exec(text)) !== null) {
      st.pendingPrWatches.delete(normalizePrUrl(m[2]));
      st.pendingPrWatches.delete("__watch__");
    }
  }
}

function runCore(args, timeoutMs = 4000) {
  try {
    const res = spawnSync("python3", [CORE_SCRIPT, ...args], {
      encoding: "utf8",
      timeout: timeoutMs,
      stdio: ["ignore", "pipe", "ignore"],
    });
    if (res.status === 0 && typeof res.stdout === "string") {
      return res.stdout.trim();
    }
  } catch {}
  return "";
}

function getFrozenMemory(sessionID) {
  const key = sessionID || "__default__";
  if (frozenMemoryBySession.has(key)) {
    return frozenMemoryBySession.get(key);
  }
  const block = runCore(["render-memory"]);
  frozenMemoryBySession.set(key, block);
  if (frozenMemoryBySession.size > 200) {
    const oldest = frozenMemoryBySession.keys().next().value;
    if (oldest) frozenMemoryBySession.delete(oldest);
  }
  return block;
}

function extractStrings(value, out = []) {
  if (typeof value === "string") {
    out.push(value);
  } else if (Array.isArray(value)) {
    for (const item of value) extractStrings(item, out);
  } else if (value && typeof value === "object") {
    for (const item of Object.values(value)) extractStrings(item, out);
  }
  return out;
}

const v2 = {
  id: "hermes-self-improvement",
  async setup(ctx) {
    // 1. Frozen per-session bounded memory injection (prefix-cache stable).
    await ctx.session.hook("context", (event) => {
      const mem = getFrozenMemory(event?.sessionID);
      if (mem && Array.isArray(event?.system)) {
        event.system.push({ text: mem });
      }
    });

    // 2. Track user turns (skipping our own review prompt) and clear T3 wakeup completions.
    if (typeof ctx?.session?.hook === "function") {
      try {
        await ctx.session.hook("prompt", (event) => {
          const sid = event?.sessionID;
          if (!sid) return;
          const st = getSessionState(sid);
          if (event?.metadata?.source === REVIEW_SOURCE) {
            st.pendingReview = true;
            return;
          }
          const promptText = extractStrings(event?.text ?? event?.prompt ?? event?.parts).join("\n");
          clearPendingFromText(st, promptText);
          st.pendingReview = false;
          st.step += 1;
          st.userTurns += 1;
        });
      } catch {}
    }

    // 3. Track SKILL.md reads, skill/memory writes, T3 delegates/PR watches, and substantive tool calls.
    if (typeof ctx?.tool?.hook === "function") {
      try {
        await ctx.tool.hook("execute.after", (event) => {
          const sid = event?.sessionID;
          if (!sid) return;
          const st = getSessionState(sid);
          st.step += 1;
          const tool = String(event?.tool || "").toLowerCase();
          if (!BOOKKEEPING_TOOLS.has(tool)) {
            st.toolIters += 1;
          }
          updatePendingFromTool(st, event?.tool, event?.input, event?.output ?? event?.result);
          const strings = extractStrings(event?.input);
          const isRead = tool === "read" || tool === "read_file" || tool === "view";
          const isWrite = tool === "write" || tool === "edit" || tool === "apply_patch";
          const isShell = tool === "bash" || tool === "shell";
          for (const s of strings) {
            if (isRead || isShell) {
              SKILL_PATH_RE.lastIndex = 0;
              let m;
              while ((m = SKILL_PATH_RE.exec(s)) !== null) {
                st.loadedSkills.add(m[1]);
              }
            }
            if (isWrite || isShell) {
              if (SKILLS_WRITE_RE.test(s)) st.toolIters = 0;
              if (s.includes("/memory/MEMORY.md") || s.includes("/memory/USER.md")) st.userTurns = 0;
            }
            if (isShell) {
              if (s.includes("memory_store.py") && /\s(?:add|patch|remove|batch)\s/.test(s)) {
                st.userTurns = 0;
              }
              if (s.includes("skill_curator.py") && /\s(?:archive|restore|prune|rollback)\s/.test(s)) {
                st.toolIters = 0;
              }
            }
          }
        });
      } catch {}
    }

    // 4. Cadenced post-turn review & skill telemetry on session idle.
    try {
      await ctx.session.hook("experimental.idle", async (event) => {
        const sid = event?.sessionID;
        if (!sid) return;
        const st = sessions.get(sid);
        if (!st) return;

        // Defer while native background tasks are still running.
        if (Array.isArray(event?.background) && event.background.length > 0) {
          if (st.loadedSkills.size > 0) {
            runCore(["record-skills", "--conv", `opencode:${sid}`, "--skills", ...st.loadedSkills]);
          }
          return;
        }

        // Skip native OpenCode subagent/child sessions so we never loop inside delegated tasks.
        try {
          if (typeof ctx?.session?.get === "function") {
            const info = await ctx.session.get({ sessionID: sid });
            if (info?.parentID) {
              if (st.loadedSkills.size > 0) {
                runCore(["record-skills", "--conv", `opencode:${sid}`, "--skills", ...st.loadedSkills]);
              }
              return;
            }
          }
        } catch {}

        // Anti-loop guard: never re-trigger immediately after our own review turn.
        if (st.pendingReview) {
          st.pendingReview = false;
          if (st.loadedSkills.size > 0) {
            runCore(["record-skills", "--conv", `opencode:${sid}`, "--skills", ...st.loadedSkills]);
          }
          return;
        }

        const coreArgs = [
          "check-review-counters",
          "--conv",
          `opencode:${sid}`,
          "--step",
          String(st.step),
          "--tool-iters",
          String(st.toolIters),
          "--user-turns",
          String(st.userTurns),
          "--skills-dir",
          "~/.agents/skills/",
          "--native-session-id",
          sid,
          "--provider",
          "opencode",
        ];
        if (st.pendingDelegates.size > 0 || st.pendingPrWatches.size > 0) {
          coreArgs.push("--fallback-pending");
        }
        if (st.loadedSkills.size > 0) {
          coreArgs.push("--skills", ...st.loadedSkills);
        }
        const raw = runCore(coreArgs);
        if (!raw) return;
        let decision = null;
        try {
          decision = JSON.parse(raw);
        } catch {
          return;
        }
        if (!decision?.due || !decision.prompt) return;

        if (decision.skill_due) st.toolIters = 0;
        if (decision.memory_due) st.userTurns = 0;
        st.pendingReview = true;

        try {
          await ctx.session.prompt({
            sessionID: sid,
            text: decision.prompt,
            metadata: { source: REVIEW_SOURCE },
          });
        } catch {
          st.pendingReview = false;
        }
      });
    } catch {}
  },
};

export default {
  ...v2,
  async server() {
    return {
      "experimental.chat.system.transform": async (input, output) => {
        const sid = input?.sessionID ?? input?.sessionId ?? input?.session?.id ?? "__v1__";
        const mem = getFrozenMemory(sid);
        if (!mem) return;
        if (output.system.length > 0) {
          output.system[output.system.length - 1] += "\n\n" + mem;
        } else {
          output.system.push(mem);
        }
      },
    };
  },
};
