import * as NodeServices from "@effect/platform-node/NodeServices";
import { assert, describe, it } from "@effect/vitest";
import * as Cause from "effect/Cause";
import * as Deferred from "effect/Deferred";
import * as Duration from "effect/Duration";
import * as Effect from "effect/Effect";
import * as Fiber from "effect/Fiber";
import * as Queue from "effect/Queue";
import * as Schema from "effect/Schema";
import * as Sink from "effect/Sink";
import * as Stream from "effect/Stream";
import * as TestClock from "effect/testing/TestClock";
import * as ChildProcess from "effect/process/ChildProcess";
import * as ChildProcessSpawner from "effect/process/ChildProcessSpawner";

import { buildPiRpcLaunch } from "./mcpInjection.ts";
import { checkPiProviderStatus } from "./status.ts";

const encoder = new TextEncoder();
const decodeRpcRequest = Schema.decodeSync(
  Schema.fromJsonString(Schema.Struct({ id: Schema.String, type: Schema.String })),
);
const encodeJsonLine = Schema.encodeSync(Schema.fromJsonString(Schema.Unknown));

function processHandle(input: {
  readonly stdout?: string;
  readonly stderr?: string;
  readonly exitCode?: number;
}) {
  const bytes = (value: string | undefined) =>
    value === undefined || value.length === 0
      ? Stream.empty
      : Stream.succeed(encoder.encode(value));
  return ChildProcessSpawner.makeHandle({
    pid: ChildProcessSpawner.ProcessId(900_000_001),
    exitCode: Effect.succeed(ChildProcessSpawner.ExitCode(input.exitCode ?? 0)),
    exitStatus: Effect.succeed({
      _tag: "Exited",
      code: ChildProcessSpawner.ExitCode(input.exitCode ?? 0),
    }),
    isRunning: Effect.succeed(false),
    kill: () => Effect.void,
    unref: Effect.succeed(Effect.void),
    stdin: Sink.drain,
    stdout: bytes(input.stdout),
    stderr: bytes(input.stderr),
    all: Stream.empty,
    getInputFd: () => Sink.drain,
    getOutputFd: () => Stream.empty,
  });
}

const piRpcProcess = (inventory: unknown, onModelRequest: Effect.Effect<void> = Effect.void) =>
  Effect.gen(function* () {
    const stdout = yield* Queue.unbounded<Uint8Array, Cause.Done>();
    let stdinBuffer = "";
    const stdin = Sink.forEach((chunk: Uint8Array) =>
      Effect.gen(function* () {
        stdinBuffer += new TextDecoder().decode(chunk);
        while (true) {
          const newline = stdinBuffer.indexOf("\n");
          if (newline === -1) return;
          const line = stdinBuffer.slice(0, newline);
          stdinBuffer = stdinBuffer.slice(newline + 1);
          if (line.length === 0) continue;
          const request = decodeRpcRequest(line);
          if (request.type === "get_available_models") {
            yield* onModelRequest;
          }
          const data =
            request.type === "get_available_models"
              ? inventory
              : request.type === "get_commands"
                ? { commands: [] }
                : {};
          yield* Queue.offer(
            stdout,
            encoder.encode(
              `${encodeJsonLine({ type: "response", id: request.id, command: request.type, success: true, data })}\n`,
            ),
          );
        }
      }),
    );
    return ChildProcessSpawner.makeHandle({
      ...processHandle({}),
      exitCode: Effect.never,
      exitStatus: Effect.never,
      isRunning: Effect.succeed(true),
      stdin,
      stdout: Stream.fromQueue(stdout),
    });
  });

const piDiscoverySpawner = (
  inventory: unknown,
  extensionFreeInventory: unknown,
  onExtensionFreeModelRequest: Effect.Effect<void> = Effect.void,
  recordedExtensionFreeArgs?: Array<ReadonlyArray<string>>,
) =>
  Effect.succeed(
    ChildProcessSpawner.make((command) => {
      const args = ChildProcess.isStandardCommand(command) ? command.args : [];
      if (args.includes("--version")) {
        return Effect.succeed(processHandle({ stdout: "pi 0.84.3\n" }));
      }
      if (args.includes("--no-extensions")) {
        recordedExtensionFreeArgs?.push(
          args.filter((arg): arg is string => typeof arg === "string"),
        );
        return piRpcProcess(extensionFreeInventory, onExtensionFreeModelRequest);
      }
      return piRpcProcess(inventory, Effect.void);
    }),
  );

const settings = {
  enabled: true,
  binaryPath: "pi",
  launchArgs: "",
  customModels: [],
} as const;

describe("Pi cold-start local hardening", () => {
  it("appends --no-skills/--no-prompt-templates/--no-themes/--no-context-files when disableResources is true", () => {
    const resourceFree = buildPiRpcLaunch({
      launchArgs: [],
      environment: {},
      mcpSession: undefined,
      extensionPath: undefined,
      ephemeral: true,
      shortLived: true,
      disableExtensions: true,
      disableTools: true,
      disableResources: true,
    });
    assert.deepEqual(resourceFree.args, [
      "--mode",
      "rpc",
      "--no-session",
      "--offline",
      "--no-extensions",
      "--no-tools",
      "--no-skills",
      "--no-prompt-templates",
      "--no-themes",
      "--no-context-files",
    ]);

    const defaultLaunch = buildPiRpcLaunch({
      launchArgs: [],
      environment: {},
      mcpSession: undefined,
      extensionPath: undefined,
      ephemeral: true,
      shortLived: true,
      disableExtensions: true,
      disableTools: true,
    });
    assert.deepEqual(defaultLaunch.args, [
      "--mode",
      "rpc",
      "--no-session",
      "--offline",
      "--no-extensions",
      "--no-tools",
    ]);
  });

  it.effect(
    "keeps waiting past 2 seconds within textGenerationTimeoutMs and passes resource skip flags",
    () =>
      Effect.gen(function* () {
        const extensionFreeArgs: Array<ReadonlyArray<string>> = [];
        const spawner = yield* piDiscoverySpawner(
          {
            models: [
              { provider: "anthropic", id: "claude-opus" },
              { provider: "extension", id: "ext-only" },
            ],
          },
          { models: [{ provider: "anthropic", id: "claude-opus" }] },
          Effect.sleep("3.5 seconds"),
          extensionFreeArgs,
        );
        const fiber = yield* checkPiProviderStatus(settings).pipe(
          Effect.provideService(ChildProcessSpawner.ChildProcessSpawner, spawner),
          Effect.forkChild,
        );
        yield* Effect.yieldNow;
        yield* TestClock.adjust("3.5 seconds");
        const snapshot = yield* Fiber.join(fiber);
        const opus = snapshot.models.find((model) => model.slug === "anthropic/claude-opus");
        const extOnly = snapshot.models.find((model) => model.slug === "extension/ext-only");
        assert.strictEqual(opus?.supportsTextGeneration, undefined);
        assert.strictEqual(extOnly?.supportsTextGeneration, false);
        assert.strictEqual(extensionFreeArgs.length, 1);
        for (const flag of [
          "--no-skills",
          "--no-prompt-templates",
          "--no-themes",
          "--no-context-files",
        ]) {
          assert.include(extensionFreeArgs[0]!, flag);
        }
      }).pipe(Effect.provide(NodeServices.layer)),
  );

  it.effect.each([
    { override: undefined, expectedTextGenTimeoutMs: 5_000 },
    { override: "2000", expectedTextGenTimeoutMs: 5_000 },
    { override: "60000", expectedTextGenTimeoutMs: 30_000 },
    { override: "2147483647", expectedTextGenTimeoutMs: Math.floor(2_147_483_647 / 2) },
  ] as const)(
    "keeps text-generation probe open up to expectedTextGenTimeoutMs - 1 with T3CODE_PI_PROBE_TIMEOUT_MS=$override",
    ({ override, expectedTextGenTimeoutMs }) =>
      Effect.gen(function* () {
        const started = yield* Deferred.make<void>();
        const spawner = yield* piDiscoverySpawner(
          {
            models: [
              { provider: "anthropic", id: "claude-opus" },
              { provider: "extension", id: "ext-only" },
            ],
          },
          { models: [{ provider: "anthropic", id: "claude-opus" }] },
          Deferred.succeed(started, undefined).pipe(
            Effect.andThen(Effect.sleep(Duration.millis(expectedTextGenTimeoutMs - 1))),
          ),
        );
        const env: NodeJS.ProcessEnv =
          override === undefined ? {} : { T3CODE_PI_PROBE_TIMEOUT_MS: override };
        const fiber = yield* checkPiProviderStatus(settings, env).pipe(
          Effect.provideService(ChildProcessSpawner.ChildProcessSpawner, spawner),
          Effect.forkChild,
        );
        yield* Deferred.await(started);
        yield* Effect.yieldNow;
        yield* TestClock.adjust(Duration.millis(expectedTextGenTimeoutMs - 1));
        const snapshot = yield* Fiber.join(fiber);
        const opus = snapshot.models.find((model) => model.slug === "anthropic/claude-opus");
        const extOnly = snapshot.models.find((model) => model.slug === "extension/ext-only");
        assert.strictEqual(snapshot.status, "ready");
        assert.strictEqual(opus?.supportsTextGeneration, undefined);
        assert.strictEqual(extOnly?.supportsTextGeneration, false);
      }).pipe(Effect.provide(NodeServices.layer)),
  );

  it.effect.each([
    { override: undefined, expectedTextGenTimeoutMs: 5_000 },
    { override: "2000", expectedTextGenTimeoutMs: 5_000 },
    { override: "60000", expectedTextGenTimeoutMs: 30_000 },
    { override: "2147483647", expectedTextGenTimeoutMs: Math.floor(2_147_483_647 / 2) },
  ] as const)(
    "bounds a hung text-generation probe at expectedTextGenTimeoutMs with T3CODE_PI_PROBE_TIMEOUT_MS=$override",
    ({ override, expectedTextGenTimeoutMs }) =>
      Effect.gen(function* () {
        const hung = yield* Deferred.make<void>();
        const spawner = yield* piDiscoverySpawner(
          {
            models: [
              { provider: "anthropic", id: "claude-opus" },
              { provider: "extension", id: "ext-only" },
            ],
          },
          { models: [{ provider: "anthropic", id: "claude-opus" }] },
          Deferred.succeed(hung, undefined).pipe(Effect.andThen(Effect.never)),
        );
        const env: NodeJS.ProcessEnv =
          override === undefined ? {} : { T3CODE_PI_PROBE_TIMEOUT_MS: override };
        const fiber = yield* checkPiProviderStatus(settings, env).pipe(
          Effect.provideService(ChildProcessSpawner.ChildProcessSpawner, spawner),
          Effect.forkChild,
        );
        yield* Deferred.await(hung);
        yield* Effect.yieldNow;
        yield* TestClock.adjust(Duration.millis(expectedTextGenTimeoutMs));
        const snapshot = yield* Fiber.join(fiber);
        const extOnly = snapshot.models.find((model) => model.slug === "extension/ext-only");
        assert.strictEqual(snapshot.status, "ready");
        assert.strictEqual(snapshot.auth.status, "authenticated");
        assert.strictEqual(extOnly?.supportsTextGeneration, undefined);
        assert.deepEqual(
          snapshot.models.map((model) => model.slug),
          ["default", "anthropic/claude-opus", "extension/ext-only"],
        );
      }).pipe(Effect.provide(NodeServices.layer)),
  );
});
