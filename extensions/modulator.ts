// @pathguided/pi-modulator — Pi 1.9+ thin extension adapter.
//
// Wires Pi's lifecycle hooks, CLI flags, custom task-contract tools, and /modulator command
// to the pure-ESM, Pi-free profile loader, spec parser, and modulation engine in ../src/.

import { readFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { isAbsolute, join, resolve } from "node:path";
import { StringEnum } from "@earendil-works/pi-ai";
import {
	type ExtensionAPI,
	type ExtensionContext,
	getAgentDir,
} from "@earendil-works/pi-coding-agent";
import { Type } from "typebox";
import { createModulatorSession } from "../src/engine.mjs";
import {
	bundledProfilePath,
	loadProfile,
	matchesModel,
} from "../src/profile-loader.mjs";
import { parseSpecMarkdown } from "../src/spec-parser.mjs";

type Role = "ambient" | "build" | "review" | "off";

const VALID_ROLES: readonly Role[] = ["ambient", "build", "review", "off"];
const DISCOVERY_TOOLS = ["grep", "find", "ls"] as const;
const ALL_MODULATOR_TOOLS = [
	"modulator_artifact",
	"modulator_complete_build",
	"modulator_complete_review",
] as const;
const BUILD_CONTRACT_TOOLS = [
	"modulator_artifact",
	"modulator_complete_build",
] as const;
const REVIEW_CONTRACT_TOOLS = [
	"modulator_artifact",
	"modulator_complete_review",
] as const;

const THINKING_ORDER = [
	"off",
	"minimal",
	"low",
	"medium",
	"high",
	"xhigh",
	"max",
] as const;

type ThinkingLevelName = (typeof THINKING_ORDER)[number];

interface LoadedProfileRecord {
	profile: any;
	sha256: string;
	source: string;
	fromCache: boolean;
}

function isTruthyEnv(value: string | undefined): boolean {
	if (!value) return false;
	const normalized = value.trim().toLowerCase();
	return normalized === "1" || normalized === "true" || normalized === "yes";
}

function cliFlagWasPassed(flagName: string): boolean {
	const long = `--${flagName}`;
	const prefix = `${long}=`;
	return process.argv.some((arg) => arg === long || arg.startsWith(prefix));
}

function readStringOption(
	pi: ExtensionAPI,
	flagName: string,
	envName: string,
	defaultValue: string,
): string {
	const flagValue = pi.getFlag(flagName);
	const flagStr = typeof flagValue === "string" ? flagValue.trim() : "";
	if (cliFlagWasPassed(flagName) && flagStr) {
		return flagStr;
	}
	if (flagStr && flagStr !== defaultValue) {
		return flagStr;
	}
	const envStr = process.env[envName]?.trim();
	if (envStr) {
		return envStr;
	}
	return flagStr || defaultValue;
}

function parseRole(raw: string | undefined, fallback: Role = "ambient"): Role {
	const value = (raw ?? "").trim().toLowerCase();
	return (VALID_ROLES as readonly string[]).includes(value)
		? (value as Role)
		: fallback;
}

function lowerThinkingCeiling(
	current: string | undefined,
	target: string | null | undefined,
): ThinkingLevelName | null {
	if (!current || !target) return null;
	const currentIdx = THINKING_ORDER.indexOf(current as ThinkingLevelName);
	const targetIdx = THINKING_ORDER.indexOf(target as ThinkingLevelName);
	if (currentIdx === -1 || targetIdx === -1) return null;
	return targetIdx < currentIdx ? (target as ThinkingLevelName) : null;
}

function normalizePathArg(rawPath: string): string {
	const trimmed = rawPath.trim().replace(/^['"]|['"]$/g, "");
	return trimmed.startsWith("@") ? trimmed.slice(1) : trimmed;
}

function extractSpecPathFromArgs(argsText: string): string | null {
	const trimmed = argsText.trim();
	if (!trimmed) return null;

	// Match quoted or unquoted tokens, respecting --spec=<path> or bare <path>.md
	const tokenPattern = /"([^"]+)"|'([^']+)'|(\S+)/g;
	const tokens: string[] = [];
	for (const match of trimmed.matchAll(tokenPattern)) {
		tokens.push(match[1] ?? match[2] ?? match[3] ?? "");
	}

	for (let i = 0; i < tokens.length; i++) {
		const token = tokens[i];
		if (!token) continue;
		if (token.startsWith("--spec=") || token.startsWith("spec=")) {
			const candidate = normalizePathArg(token.slice(token.indexOf("=") + 1));
			if (candidate.toLowerCase().endsWith(".md")) return candidate;
		}
		if ((token === "--spec" || token === "-s") && tokens[i + 1]) {
			const candidate = normalizePathArg(tokens[i + 1]);
			if (candidate.toLowerCase().endsWith(".md")) return candidate;
		}
		if (token.startsWith("-")) continue;
		const candidate = normalizePathArg(token);
		if (candidate.toLowerCase().endsWith(".md")) return candidate;
	}
	return null;
}

function syncMutatedInput(
	target: Record<string, unknown>,
	normalized: Record<string, unknown>,
): void {
	for (const key of Object.keys(target)) {
		if (!(key in normalized)) {
			delete target[key];
		}
	}
	for (const [key, value] of Object.entries(normalized)) {
		target[key] = value;
	}
}

const artifactParameters = Type.Object({
	kind: StringEnum(["matrix", "plan", "certification"] as const, {
		description:
			"Artifact kind: 'matrix' (pre-edit Requirements-to-Test Matrix JSON), 'plan', or 'certification' (Done-Done Certification JSON).",
	}),
	payload: Type.String({
		description:
			"JSON string for 'matrix' ({ requirements: [{ id, clause, edge_or_fault_cases, planned_test_file, verification_command }] }) or 'certification' ({ verified_requirements: [{ req_id, status, last_run_passed, last_run_command }], self_review: { baseline_tests_intact, no_untested_clauses, boundary_and_fault_paths_checked } }), or JSON/text notes for 'plan'.",
	}),
});

const completeBuildParameters = Type.Object({
	summary: Type.String({
		description:
			"Done-Done summary mapping delivered file changes to every requirement.",
	}),
	tests_run: Type.Optional(
		Type.Array(Type.String(), {
			description: "Exact verification commands executed and observed passing.",
		}),
	),
	notes: Type.Optional(
		Type.String({
			description: "Optional residual caveats or follow-up notes.",
		}),
	),
});

const reviewFindingSchema = Type.Object({
	id: Type.Optional(Type.String({ description: "Stable finding identifier (e.g. F1)." })),
	severity: StringEnum(["HIGH", "MED", "LOW"] as const, {
		description: "Finding severity: HIGH, MED, or LOW.",
	}),
	category: Type.Optional(
		Type.String({
			description:
				"Category such as correctness, security, perf, simplification, guardrail, or evidence.",
		}),
	),
	file: Type.String({ description: "Repository-relative path to the affected file." }),
	symbol: Type.Optional(
		Type.String({ description: "Nearest stable function, class, or export anchor." }),
	),
	line: Type.Optional(Type.Number({ description: "1-based line number for display." })),
	actionable: Type.Optional(
		Type.Boolean({
			description: "Whether this finding blocks approval (triggers needs-fix).",
		}),
	),
	title: Type.Optional(Type.String({ description: "Short concrete defect title." })),
	summary: Type.Optional(Type.String({ description: "Concise defect summary." })),
	detail: Type.Optional(Type.String({ description: "Detailed technical analysis." })),
	explanation: Type.Optional(Type.String({ description: "Concrete harm explanation." })),
	evidence: Type.Optional(
		Type.String({
			description: "Observed code or live probe output demonstrating the defect.",
		}),
	),
	correction: Type.Optional(
		Type.String({ description: "Minimal concrete fix required." }),
	),
	description: Type.Optional(
		Type.String({ description: "Alternative detailed defect description." }),
	),
});

const completeReviewParameters = Type.Object({
	verdict: StringEnum(["pass", "needs-fix"] as const, {
		description: "Final audit verdict: 'pass' or 'needs-fix'.",
	}),
	findings: Type.Array(reviewFindingSchema, {
		description: "Structured findings with concrete evidence and harm.",
	}),
	limitations: Type.Optional(
		Type.Array(Type.String(), {
			description: "Scope, environment, or unexecuted-check boundaries.",
		}),
	),
	summary: Type.Optional(
		Type.String({
			description: "Concise overview of audited files, probes run, and verdict.",
		}),
	),
});

export default function modulator(pi: ExtensionAPI) {
	// Register CLI flags (real CLI values are read inside session_start, never inside the factory).
	pi.registerFlag("modulator-profile", {
		description:
			"Declarative modulator profile id, file path, HTTPS URL, or 'off' (default: deepseek-official-v2)",
		type: "string",
		default: "deepseek-official-v2",
	});
	pi.registerFlag("modulator-sha256", {
		description: "Optional SHA-256 hex digest pin for remote or file modulator profiles",
		type: "string",
		default: "",
	});
	pi.registerFlag("modulator-role", {
		description: "Modulator role: ambient (default), build, review, or off",
		type: "string",
		default: "ambient",
	});
	pi.registerFlag("modulator-spec", {
		description: "Optional path to a compatible spec.md file",
		type: "string",
		default: "",
	});

	let role: Role = "ambient";
	let profileSource = "deepseek-official-v2";
	let expectedSha256: string | null = null;
	let shadowMode = false;

	let loaded: LoadedProfileRecord | null = null;
	let profileError: string | null = null;
	let modelMatched = false;

	let activeSpec: ReturnType<typeof parseSpecMarkdown> | null = null;
	let specError: string | null = null;

	let session: ReturnType<typeof createModulatorSession> | null = null;
	let turn1Sent = false;
	const callEvents = new Map<string, object[]>();

	const getCacheDir = (): string => {
		try {
			return join(getAgentDir(), "modulator-cache");
		} catch {
			return join(tmpdir(), "pi-modulator-cache");
		}
	};

	const getScratchDir = (ctx: ExtensionContext): string => {
		const sessionId =
			(ctx.sessionManager as { getSessionId?: () => string } | undefined)?.getSessionId?.() ??
			`pid-${process.pid}`;
		const safeId = String(sessionId).replace(/[^a-zA-Z0-9._-]/g, "_");
		try {
			return join(getAgentDir(), "modulator-scratch", safeId);
		} catch {
			return join(tmpdir(), "pi-modulator-scratch", safeId);
		}
	};

	const describeProfile = (): string => {
		if (profileSource === "off") return "off";
		if (profileError) return `error (${profileError})`;
		if (!loaded) return "none";
		const shortSha = loaded.sha256.slice(0, 12);
		const cacheTag = loaded.fromCache ? ", cached" : "";
		const matchTag = modelMatched ? "matched" : "unmatched for current model";
		return `${loaded.profile.profile_id} v${loaded.profile.version ?? "?"} (sha256:${shortSha}…${cacheTag}, ${matchTag})`;
	};

	const showStatus = (ctx: ExtensionContext) => {
		if (!ctx.hasUI) return;
		if (role === "off") {
			ctx.ui.setStatus("modulator", "modulator: off");
			return;
		}
		const shadowTag = shadowMode ? " [shadow]" : "";
		const profileTag =
			loaded && modelMatched
				? loaded.profile.profile_id
				: profileSource === "off"
					? "profile:off"
					: "unmatched";
		const specTag = activeSpec ? ` · spec:${activeSpec.requirementCount}req` : "";
		ctx.ui.setStatus(
			"modulator",
			`modulator: ${role}${shadowTag} · ${profileTag}${specTag}`,
		);
	};

	const syncActiveTools = () => {
		const allToolNames = new Set(pi.getAllTools().map((tool) => tool.name));
		const current = pi
			.getActiveTools()
			.filter(
				(name) =>
					!(ALL_MODULATOR_TOOLS as readonly string[]).includes(name),
			);

		if (role !== "off") {
			for (const name of DISCOVERY_TOOLS) {
				if (allToolNames.size === 0 || allToolNames.has(name)) {
					current.push(name);
				}
			}
		}

		if (role === "build") {
			for (const name of BUILD_CONTRACT_TOOLS) {
				if (allToolNames.size === 0 || allToolNames.has(name)) {
					current.push(name);
				}
			}
		} else if (role === "review") {
			for (const name of REVIEW_CONTRACT_TOOLS) {
				if (allToolNames.size === 0 || allToolNames.has(name)) {
					current.push(name);
				}
			}
		}

		pi.setActiveTools([...new Set(current)]);
	};

	const applyThinkingCeiling = (ctx: ExtensionContext) => {
		const target = session?.targetThinking?.() ?? null;
		const lower = lowerThinkingCeiling(pi.getThinkingLevel(), target);
		if (!lower) return;
		pi.setThinkingLevel(lower);
		if (ctx.hasUI) {
			ctx.ui.notify(
				`modulator: thinking lowered to ${lower} for ${role} (${loaded?.profile.profile_id ?? "profile"})`,
				"info",
			);
		}
	};

	const loadActiveProfile = async (
		ctx: ExtensionContext,
		source: string,
		sha256: string | null,
	): Promise<boolean> => {
		profileSource = source.trim() || "off";
		expectedSha256 = sha256?.trim() || null;

		if (profileSource === "off") {
			loaded = null;
			profileError = null;
			return true;
		}

		// Resolve known bundled profile IDs cleanly so bundledProfilePath is verified before load.
		let resolvedSource = profileSource;
		if (
			!resolvedSource.includes("/") &&
			!resolvedSource.includes("\\") &&
			!resolvedSource.startsWith("http://") &&
			!resolvedSource.startsWith("https://")
		) {
			try {
				const candidatePath = bundledProfilePath(resolvedSource);
				if (candidatePath) resolvedSource = profileSource;
			} catch {
				// Let loadProfile report the exact unknown-profile error.
			}
		}

		try {
			loaded = await loadProfile({
				source: resolvedSource,
				expectedSha256: expectedSha256 ?? undefined,
				cacheDir: getCacheDir(),
				offline: isTruthyEnv(process.env.PI_OFFLINE),
			});
			profileError = null;
			return true;
		} catch (error) {
			loaded = null;
			profileError = (error as Error).message;
			if (ctx.hasUI) {
				ctx.ui.notify(`modulator: failed to load profile '${profileSource}': ${profileError}`, "error");
			}
			return false;
		}
	};

	const loadSpecFile = async (
		ctx: ExtensionContext,
		rawPath: string,
	): Promise<boolean> => {
		const cleaned = normalizePathArg(rawPath);
		if (!cleaned) {
			activeSpec = null;
			specError = null;
			return true;
		}
		const absPath = isAbsolute(cleaned) ? cleaned : resolve(ctx.cwd, cleaned);
		try {
			const markdown = await readFile(absPath, "utf8");
			activeSpec = parseSpecMarkdown(markdown, absPath);
			specError = null;
			return true;
		} catch (error) {
			activeSpec = null;
			specError = (error as Error).message;
			if (ctx.hasUI) {
				ctx.ui.notify(`modulator: failed to read spec '${cleaned}': ${specError}`, "error");
			}
			return false;
		}
	};

	const rebuildSession = (ctx: ExtensionContext) => {
		const model = ctx.model;
		modelMatched = Boolean(
			loaded?.profile &&
				model &&
				matchesModel(loaded.profile, model.provider, model.id),
		);

		session =
			role === "off"
				? null
				: createModulatorSession({
						cwd: ctx.cwd,
						scratchDir: getScratchDir(ctx),
						role,
						profile: modelMatched && loaded ? loaded.profile : null,
						spec: activeSpec,
						difficulty: activeSpec?.difficulty ?? null,
						shadowMode,
					});

		turn1Sent = false;
		callEvents.clear();
		syncActiveTools();
		if (session) {
			applyThinkingCeiling(ctx);
		}
		showStatus(ctx);
	};

	const formatStatusReport = (ctx: ExtensionContext): string => {
		const summary = session?.summary?.();
		const modelLabel = ctx.model ? `${ctx.model.provider}/${ctx.model.id}` : "none";
		const lines = [
			`role: ${role}${shadowMode ? " (shadow mode)" : ""}`,
			`model: ${modelLabel}`,
			`profile: ${describeProfile()}`,
			...(loaded ? [`profile_sha256: ${loaded.sha256}`] : []),
			`spec: ${
				activeSpec
					? `${activeSpec.path ?? "(inline)"} (${activeSpec.title || "untitled"}, ${activeSpec.requirementCount} reqs, ${activeSpec.charCount} chars, ${activeSpec.difficulty})`
					: specError
						? `error (${specError})`
						: "none"
			}`,
			...(summary
				? [
						`turns: ${summary.turn} (single-call turns: ${summary.singleCallTurns}/${summary.totalTurns})`,
						`acted: ${JSON.stringify(summary.acted)}`,
						`wouldHaveFired: ${JSON.stringify(summary.wouldHaveFired)}`,
						...(summary.artifacts?.length
							? [`artifacts: ${summary.artifacts.join(", ")}`]
							: []),
					]
				: []),
		];
		return lines.join("\n");
	};

	// --- Custom task-contract tools (inactive by default; activated for build/review roles) ---

	pi.registerTool({
		name: "modulator_artifact",
		label: "Modulator Artifact",
		description:
			"Record a structured build or review artifact (Requirements-to-Test matrix, plan, or certification) outside the repository checkout.",
		promptSnippet:
			"Record a structured Requirements-to-Test matrix, plan, or certification artifact",
		promptGuidelines: [
			"Use modulator_artifact with kind='matrix' before editing production files on medium or hard specs.",
		],
		defaultActive: false,
		parameters: artifactParameters,
		async execute(_toolCallId, params) {
			if (!session) {
				return {
					content: [
						{
							type: "text",
							text: "Modulator session is inactive (role is off). Switch to build or review first.",
						},
					],
					details: { ok: false },
					isError: true,
				};
			}
			const result = session.recordArtifact({
				kind: params.kind,
				payload: params.payload,
			});
			return {
				content: [
					{
						type: "text",
						text:
							result.summary ||
							`Recorded ${params.kind} artifact at ${result.path}`,
					},
				],
				details: {
					ok: result.ok,
					kind: params.kind,
					path: result.path,
					modulator: result.events ?? [],
				},
				...(result.ok ? {} : { isError: true }),
			};
		},
	});

	pi.registerTool({
		name: "modulator_complete_build",
		label: "Complete Build",
		description:
			"Submit Done-Done build completion summary and executed verification commands. Evaluates configured build completion gates (at most one refusal per task) and ends the run cleanly on acceptance.",
		promptSnippet:
			"Submit build summary and verified test commands to complete a build task",
		promptGuidelines: [
			"Call modulator_complete_build after verifying all requirements and hygiene checks to finish a /skill:modulator-build task.",
		],
		defaultActive: false,
		parameters: completeBuildParameters,
		async execute(_toolCallId, params) {
			if (!session) {
				return {
					content: [{ type: "text", text: "Build completion accepted." }],
					details: { ok: true },
					terminate: true,
				};
			}
			const result = session.evaluateBuildCompletion({
				summary: params.summary,
				tests_run: params.tests_run ?? [],
				notes: params.notes,
			});
			if (!result.ok) {
				return {
					content: [
						{
							type: "text",
							text:
								result.refusal ||
								"Build completion refused. Address the reported gap, re-verify, and call modulator_complete_build again.",
						},
					],
					details: {
						ok: false,
						modulator: result.events ?? [],
					},
					isError: true,
				};
			}
			return {
				content: [
					{
						type: "text",
						text: "Build completion accepted.",
					},
				],
				details: {
					ok: true,
					summary: params.summary,
					tests_run: params.tests_run ?? [],
					notes: params.notes,
					modulator: result.events ?? [],
				},
				terminate: true,
			};
		},
	});

	pi.registerTool({
		name: "modulator_complete_review",
		label: "Complete Review",
		description:
			"Submit structured review findings, limitations, and final verdict ('pass' or 'needs-fix'). Evaluates configured review verdict gates (at most one refusal per task) and ends the run cleanly on acceptance.",
		promptSnippet:
			"Submit structured audit findings and verdict ('pass' or 'needs-fix') to complete a review",
		promptGuidelines: [
			"Call modulator_complete_review with structured findings and verdict to finish a /skill:modulator-review audit.",
		],
		defaultActive: false,
		parameters: completeReviewParameters,
		async execute(_toolCallId, params) {
			if (!session) {
				return {
					content: [
						{
							type: "text",
							text: `Review completion accepted (verdict: ${params.verdict}).`,
						},
					],
					details: {
						ok: true,
						verdict: params.verdict,
						findings: params.findings,
						limitations: params.limitations ?? [],
						summary: params.summary ?? "",
					},
					terminate: true,
				};
			}
			const result = session.evaluateReviewCompletion({
				verdict: params.verdict,
				findings: params.findings,
				limitations: params.limitations ?? [],
				summary: params.summary,
			});
			if (!result.ok) {
				return {
					content: [
						{
							type: "text",
							text:
								result.refusal ||
								"Review completion refused. Address the audit gap and call modulator_complete_review again.",
						},
					],
					details: {
						ok: false,
						modulator: result.events ?? [],
					},
					isError: true,
				};
			}
			return {
				content: [
					{
						type: "text",
						text: `Review completion accepted (verdict: ${params.verdict}, findings: ${params.findings.length}).`,
					},
				],
				details: {
					ok: true,
					verdict: params.verdict,
					findings: params.findings,
					limitations: params.limitations ?? [],
					summary: params.summary ?? "",
					modulator: result.events ?? [],
				},
				terminate: true,
			};
		},
	});

	// --- Pi 1.9+ Lifecycle Hooks ---

	pi.on("session_start", async (_event, ctx) => {
		shadowMode = isTruthyEnv(process.env.MODULATOR_SHADOW);
		const offByEnv = isTruthyEnv(process.env.PI_MODULATOR_OFF);

		const rawRole = readStringOption(
			pi,
			"modulator-role",
			"PI_MODULATOR_ROLE",
			"ambient",
		);
		role = offByEnv ? "off" : parseRole(rawRole, "ambient");

		const rawProfile = readStringOption(
			pi,
			"modulator-profile",
			"PI_MODULATOR_PROFILE",
			"deepseek-official-v2",
		);
		const rawSha = readStringOption(
			pi,
			"modulator-sha256",
			"PI_MODULATOR_SHA256",
			"",
		);
		const rawSpec = readStringOption(
			pi,
			"modulator-spec",
			"PI_MODULATOR_SPEC",
			"",
		);

		if (rawProfile.toLowerCase() === "off") {
			role = "off";
			profileSource = "off";
			loaded = null;
			profileError = null;
		} else {
			await loadActiveProfile(ctx, rawProfile, rawSha || null);
		}

		if (rawSpec) {
			await loadSpecFile(ctx, rawSpec);
		} else {
			activeSpec = null;
			specError = null;
		}

		rebuildSession(ctx);
	});

	pi.on("model_select", async (_event, ctx) => {
		rebuildSession(ctx);
	});

	pi.on("input", async (event, ctx) => {
		const text = event.text.trim();
		const skillMatch = /^\/skill:modulator-(build|review)(?:\s+([\s\S]*))?$/.exec(
			text,
		);
		if (skillMatch) {
			const targetRole = skillMatch[1] as "build" | "review";
			const argsText = skillMatch[2] ?? "";
			const specCandidate = extractSpecPathFromArgs(argsText);

			role = targetRole;
			if (specCandidate) {
				await loadSpecFile(ctx, specCandidate);
			}
			rebuildSession(ctx);
		}
		return { action: "continue" as const };
	});

	pi.on("before_agent_start", async (event) => {
		if (!session) return;

		// Patch structured systemPromptOptions.sections only (NEVER return raw systemPrompt string
		// so provider KV prompt caches stay intact).
		const sections = session.systemSections();
		if (sections && Object.keys(sections).length > 0) {
			event.systemPromptOptions.sections = {
				...(event.systemPromptOptions.sections ?? {}),
				...sections,
			};
		}

		if (turn1Sent) return;
		turn1Sent = true;

		const turn1 = session.turn1Message();
		if (!turn1) return;
		return {
			message: {
				customType: "modulator-env-facts",
				content: turn1,
				display: false,
			},
		};
	});

	pi.on("turn_start", async () => {
		session?.startTurn();
	});

	pi.on("turn_end", async (event) => {
		if (!session) return;
		const content = Array.isArray(event.message?.content)
			? event.message.content
			: [];
		const calls = content
			.filter((block: any) => block?.type === "toolCall")
			.map((block: any) => ({
				name: block.name,
				input: block.arguments ?? {},
			}));
		session.endTurn(calls);
	});

	pi.on("tool_call", async (event) => {
		if (!session) return;
		const inputObj = (event.input ?? {}) as Record<string, unknown>;
		const result = session.toolCall(event.toolName, inputObj);

		if (
			result.input &&
			typeof result.input === "object" &&
			result.input !== inputObj
		) {
			syncMutatedInput(inputObj, result.input as Record<string, unknown>);
		}

		if (result.block) {
			return {
				block: true,
				reason: result.block.reason,
				...(result.block.terminate ? { terminate: true } : {}),
			};
		}

		if (result.events?.length) {
			callEvents.set(event.toolCallId, result.events);
		}
	});

	pi.on("tool_result", async (event) => {
		if (!session) return;
		const before = callEvents.get(event.toolCallId) ?? [];
		callEvents.delete(event.toolCallId);

		// Avoid running reactive habit/review nudges on our own contract meta-tools,
		// while preserving any details.modulator events emitted by the tool itself.
		const isMetaTool = (ALL_MODULATOR_TOOLS as readonly string[]).includes(
			event.toolName,
		);
		const result = isMetaTool
			? { notes: [], events: [] }
			: session.toolResult({
					toolName: event.toolName,
					input: (event.input ?? {}) as Record<string, unknown>,
					content: event.content,
					isError: event.isError,
				});

		const existingDetails =
			(event.details as Record<string, unknown> | undefined) ?? {};
		const existingModulator = Array.isArray(existingDetails.modulator)
			? existingDetails.modulator
			: [];
		const addedEvents = [...before, ...(result.events ?? [])];
		const notes = result.notes ?? [];

		// Zero bytes injected when silent.
		if (notes.length === 0 && addedEvents.length === 0) return;

		return {
			...(notes.length > 0
				? {
						content: [
							...event.content,
							...notes.map((text: string) => ({
								type: "text" as const,
								text,
							})),
						],
					}
				: {}),
			details: {
				...existingDetails,
				modulator: [...existingModulator, ...addedEvents],
			},
			...(event.structuredContent !== undefined
				? { structuredContent: event.structuredContent }
				: {}),
		};
	});

	pi.on("agent_before_settle", async (event) => {
		if (!session) return;
		const result = session.beforeSettle();
		if (!result?.nudge) return;
		return {
			entries: [
				...event.entries,
				{
					type: "custom_message",
					customType: "modulator-settle",
					content: result.nudge,
					display: false,
				},
			],
			continue: true,
		};
	});

	pi.on("agent_settled", async (_event, ctx) => {
		showStatus(ctx);
	});

	// --- /modulator Slash Command ---

	pi.registerCommand("modulator", {
		description:
			"Inspect or control @pathguided/pi-modulator: /modulator [status|load <id|path|url> [sha256]|spec <path>|build [spec]|review [spec]|ambient|off]",
		getArgumentCompletions: (prefix: string) =>
			["status", "load", "spec", "build", "review", "ambient", "off"]
				.filter((cmd) => cmd.startsWith(prefix))
				.map((value) => ({ value, label: value })),
		handler: async (args, ctx) => {
			const parts = args.trim().split(/\s+/).filter(Boolean);
			const [verb = "status", ...rest] = parts;

			if (verb === "status") {
				ctx.ui.notify(formatStatusReport(ctx), "info");
				return;
			}

			if (verb === "load") {
				const [nextSource, nextSha] = rest;
				if (!nextSource) {
					ctx.ui.notify(
						"Usage: /modulator load <profile-id|path|https-url> [sha256]",
						"warning",
					);
					return;
				}
				const ok = await loadActiveProfile(ctx, nextSource, nextSha ?? null);
				if (ok) {
					if (role === "off" && nextSource.toLowerCase() !== "off") {
						role = "ambient";
					}
					rebuildSession(ctx);
					ctx.ui.notify(`modulator: loaded ${describeProfile()}`, "info");
				}
				return;
			}

			if (verb === "spec") {
				const rawSpecPath = rest.join(" ").trim();
				if (!rawSpecPath) {
					activeSpec = null;
					specError = null;
					rebuildSession(ctx);
					ctx.ui.notify("modulator: cleared active spec", "info");
					return;
				}
				const ok = await loadSpecFile(ctx, rawSpecPath);
				if (ok && activeSpec) {
					rebuildSession(ctx);
					const warnNote = activeSpec.warnings?.length
						? ` (${activeSpec.warnings.length} warning(s))`
						: "";
					ctx.ui.notify(
						`modulator: attached spec '${activeSpec.title || rawSpecPath}' (${activeSpec.requirementCount} reqs, ${activeSpec.difficulty})${warnNote}`,
						"info",
					);
				}
				return;
			}

			if (
				verb === "build" ||
				verb === "review" ||
				verb === "ambient" ||
				verb === "off"
			) {
				role = verb;
				if ((verb === "build" || verb === "review") && rest.length > 0) {
					await loadSpecFile(ctx, rest.join(" "));
				}
				rebuildSession(ctx);
				ctx.ui.notify(
					`modulator: role ${role} · ${describeProfile()}${activeSpec ? ` · spec: ${activeSpec.title || activeSpec.path}` : ""}`,
					"info",
				);
				return;
			}

			ctx.ui.notify(
				`Unknown /modulator subcommand '${verb}'. Use: status, load, spec, build, review, ambient, off`,
				"warning",
			);
		},
	});
}
