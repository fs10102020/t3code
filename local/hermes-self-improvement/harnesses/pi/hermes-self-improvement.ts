// hermes-self-improvement.ts — Hermes-style self-improvement extension for Pi (@earendil-works/pi-coding-agent).
// Injects frozen session-start bounded memory (prefix-cache stable via systemPromptOptions.sections),
// records SKILL.md usage telemetry, and runs a loop-safe cadenced review pass at agent_before_settle.

import { spawnSync } from "node:child_process";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";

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
const REVIEW_CUSTOM_TYPE = "hermes-self-improvement-review";

function runCore(args: string[], timeoutMs = 4000): string {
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

function extractStrings(value: unknown, out: string[] = []): string[] {
	if (typeof value === "string") {
		out.push(value);
	} else if (Array.isArray(value)) {
		for (const item of value) extractStrings(item, out);
	} else if (value && typeof value === "object") {
		for (const item of Object.values(value)) extractStrings(item, out);
	}
	return out;
}

function parseJsonObject(value: unknown): Record<string, unknown> | null {
	if (value && typeof value === "object" && !Array.isArray(value)) {
		return value as Record<string, unknown>;
	}
	if (typeof value !== "string") return null;
	const trimmed = value.trim();
	if (!trimmed.includes("{")) return null;
	try {
		const direct = JSON.parse(trimmed);
		if (direct && typeof direct === "object" && !Array.isArray(direct)) {
			return direct as Record<string, unknown>;
		}
	} catch {}
	const start = trimmed.indexOf("{");
	const end = trimmed.lastIndexOf("}");
	if (start !== -1 && end > start) {
		try {
			const slice = JSON.parse(trimmed.slice(start, end + 1));
			if (slice && typeof slice === "object" && !Array.isArray(slice)) {
				return slice as Record<string, unknown>;
			}
		} catch {}
	}
	return null;
}

function normalizePrUrl(url: string): string {
	const cleaned = url.trim().replace(/^"|"$/g, "");
	const m = PR_URL_RE.exec(cleaned);
	return m ? `${m[1].toLowerCase()}#${m[2]}` : cleaned;
}

function prWatchKey(
	args: Record<string, unknown> | null,
	parsed: Record<string, unknown> | null,
): string {
	for (const src of [parsed, args]) {
		if (!src) continue;
		if (typeof src.url === "string" && src.url.trim()) return normalizePrUrl(src.url);
		if (typeof src.repository === "string" && src.repository.trim() && src.number != null) {
			return `${src.repository.trim().toLowerCase()}#${String(src.number).trim()}`;
		}
	}
	return "__watch__";
}

export default function (pi: ExtensionAPI) {
	let frozenMemory = "";
	let sessionId = "";
	let step = 0;
	let userTurns = 0;
	let toolIters = 0;
	let reviewJustTriggered = false;
	const loadedSkills = new Set<string>();
	const pendingDelegates = new Set<string>();
	const pendingPrWatches = new Set<string>();

	function resetSession(newSessionId: string) {
		sessionId = newSessionId || `pi-${Date.now()}`;
		frozenMemory = runCore(["render-memory"]);
		step = 0;
		userTurns = 0;
		toolIters = 0;
		reviewJustTriggered = false;
		loadedSkills.clear();
		pendingDelegates.clear();
		pendingPrWatches.clear();
	}

	function clearPendingFromText(text: string) {
		if (!text) return;
		if (pendingDelegates.size > 0) {
			DELEGATE_WAKEUP_RE.lastIndex = 0;
			let m: RegExpExecArray | null;
			while ((m = DELEGATE_WAKEUP_RE.exec(text)) !== null) {
				pendingDelegates.delete(m[1]);
			}
		}
		if (pendingPrWatches.size > 0) {
			PR_WATCH_STOPPED_RE.lastIndex = 0;
			let m: RegExpExecArray | null;
			while ((m = PR_WATCH_STOPPED_RE.exec(text)) !== null) {
				pendingPrWatches.delete(normalizePrUrl(m[2]));
				pendingPrWatches.delete("__watch__");
			}
		}
	}

	function updatePendingFromToolResult(
		toolName: string,
		input: unknown,
		structuredContent: unknown,
		content: unknown,
		isError: boolean,
	) {
		if (isError) return;
		let effective = String(toolName || "").toLowerCase();
		let args: Record<string, unknown> =
			input && typeof input === "object" && !Array.isArray(input)
				? (input as Record<string, unknown>)
				: {};
		if (effective.endsWith("tool_call")) {
			const innerName = String(args.name || "").trim().toLowerCase();
			if (innerName) {
				effective = innerName;
				const innerArgs = parseJsonObject(args.arguments);
				if (innerArgs) args = innerArgs;
			}
		}

		const parsed =
			parseJsonObject(structuredContent) || parseJsonObject(extractStrings(content).join("\n"));

		if (effective.endsWith("delegate_task")) {
			const tid = typeof parsed?.taskId === "string" ? parsed.taskId.trim() : "";
			if (tid) {
				const status = String(parsed?.status || "").toLowerCase();
				const workState = String(parsed?.workState || "").toLowerCase();
				if (TERMINAL_DELEGATE_STATUSES.has(status) || workState === "result_available") {
					pendingDelegates.delete(tid);
				} else if (
					ACTIVE_DELEGATE_STATUSES.has(status) ||
					ACTIVE_DELEGATE_WORK_STATES.has(workState) ||
					(!status && !workState && String(args.mode || "async").toLowerCase() !== "wait")
				) {
					pendingDelegates.add(tid);
				}
			}
		} else if (effective.endsWith("task_cancel")) {
			const tid = String(args.taskId || "").trim();
			if (tid) pendingDelegates.delete(tid);
		} else if (effective.endsWith("task_status")) {
			const tid = typeof parsed?.taskId === "string" ? parsed.taskId.trim() : "";
			const status = String(parsed?.status || "").toLowerCase();
			const workState = String(parsed?.workState || "").toLowerCase();
			if (tid && (TERMINAL_DELEGATE_STATUSES.has(status) || workState === "result_available")) {
				pendingDelegates.delete(tid);
			}
		} else if (effective.endsWith("unwatch_pull_request")) {
			pendingPrWatches.delete(prWatchKey(args, parsed));
			pendingPrWatches.delete("__watch__");
		} else if (effective.endsWith("watch_pull_request")) {
			if (!(parsed && (parsed.watching === false || parsed.error))) {
				pendingPrWatches.add(prWatchKey(args, parsed));
			}
		}
	}

	pi.on("session_start", async (_event, ctx) => {
		const sid = typeof ctx?.sessionManager?.getSessionId === "function" ? ctx.sessionManager.getSessionId() : "";
		resetSession(sid);
	});

	pi.on("before_agent_start", async (event, ctx) => {
		if (!sessionId) {
			const sid = typeof ctx?.sessionManager?.getSessionId === "function" ? ctx.sessionManager.getSessionId() : "";
			resetSession(sid);
		}
		if (event.messageType === "user") {
			step += 1;
			userTurns += 1;
			reviewJustTriggered = false;
			if (typeof event.prompt === "string") {
				clearPendingFromText(event.prompt);
			}
		}
		if (frozenMemory && event.systemPromptOptions?.sections) {
			event.systemPromptOptions.sections["hermes_memory"] = frozenMemory;
		}
	});

	pi.on("tool_call", async (event) => {
		step += 1;
		const tool = String(event.toolName || "").toLowerCase();
		const strings = extractStrings(event.input);
		const isRead = tool === "read" || tool === "read_file";
		const isWrite = tool === "write" || tool === "edit";
		const isShell = tool === "bash";

		for (const s of strings) {
			if (isRead || isShell) {
				SKILL_PATH_RE.lastIndex = 0;
				let m: RegExpExecArray | null;
				while ((m = SKILL_PATH_RE.exec(s)) !== null) {
					loadedSkills.add(m[1]);
				}
			}
			if (isWrite || isShell) {
				if (SKILLS_WRITE_RE.test(s)) toolIters = 0;
				if (s.includes("/memory/MEMORY.md") || s.includes("/memory/USER.md")) userTurns = 0;
			}
			if (isShell) {
				if (s.includes("memory_store.py") && /\s(?:add|patch|remove|batch)\s/.test(s)) {
					userTurns = 0;
				}
				if (s.includes("skill_curator.py") && /\s(?:archive|restore|prune|rollback)\s/.test(s)) {
					toolIters = 0;
				}
			}
		}
	});

	pi.on("tool_result", async (event) => {
		updatePendingFromToolResult(
			String((event as { toolName?: string }).toolName || ""),
			event.input,
			event.structuredContent,
			event.content,
			Boolean(event.isError),
		);
	});

	pi.on("turn_end", async (event) => {
		if (Array.isArray(event.toolResults) && event.toolResults.length > 0) {
			toolIters += 1;
		}
	});

	pi.on("agent_before_settle", async (event, ctx) => {
		const sid =
			sessionId ||
			(typeof ctx?.sessionManager?.getSessionId === "function" ? ctx.sessionManager.getSessionId() : "");
		if (!sid) return;

		if (reviewJustTriggered) {
			reviewJustTriggered = false;
			if (loadedSkills.size > 0) {
				runCore(["record-skills", "--conv", `pi:${sid}`, "--skills", ...loadedSkills]);
			}
			return;
		}

		// check-review-counters authoritatively checks T3 Code's statev2.sqlite (delegated children,
		// pending steers, queued/preparing/starting runs, PR watches, thread waits, subagents,
		// fail-closed on SQLite busy) and falls back to --fallback-pending in standalone Pi.
		const coreArgs = [
			"check-review-counters",
			"--conv",
			`pi:${sid}`,
			"--step",
			String(step),
			"--tool-iters",
			String(toolIters),
			"--user-turns",
			String(userTurns),
			"--skills-dir",
			"~/.agents/skills/",
			"--native-session-id",
			sid,
			"--provider",
			"pi",
		];
		if (pendingDelegates.size > 0 || pendingPrWatches.size > 0) {
			coreArgs.push("--fallback-pending");
		}
		if (loadedSkills.size > 0) {
			coreArgs.push("--skills", ...loadedSkills);
		}
		const raw = runCore(coreArgs);
		if (!raw) return;

		let decision: { due?: boolean; skill_due?: boolean; memory_due?: boolean; prompt?: string } | null = null;
		try {
			decision = JSON.parse(raw);
		} catch {
			return;
		}
		if (!decision?.due || !decision.prompt) return;

		if (decision.skill_due) toolIters = 0;
		if (decision.memory_due) userTurns = 0;
		reviewJustTriggered = true;

		return {
			entries: [
				...event.entries,
				{
					type: "custom_message",
					customType: REVIEW_CUSTOM_TYPE,
					content: decision.prompt,
					display: false,
				},
			],
			continue: true,
		};
	});
}
