import * as NodeCrypto from "@effect/platform-node/NodeCrypto";
import * as NodeServices from "@effect/platform-node/NodeServices";
import { expect, it } from "@effect/vitest";
import * as HostProcess from "@t3tools/shared/HostProcess";
import * as Effect from "effect/Effect";
import * as FileSystem from "effect/FileSystem";
import * as Layer from "effect/Layer";
import * as Path from "effect/Path";
import * as Sink from "effect/Sink";
import * as Stream from "effect/Stream";
import { HttpClient } from "effect/http";
import * as ChildProcessSpawner from "effect/process/ChildProcessSpawner";

import * as AntigravityInstallation from "./AntigravityInstallation.ts";
import * as ModelManifest from "./ModelManifest.ts";

const makeLocalInstallation = Effect.fn("test.makeLocalAntigravityInstallation")(function* (input: {
  readonly baseDir: string;
  readonly spawner: ChildProcessSpawner.ChildProcessSpawner["Service"];
  readonly environment: NodeJS.ProcessEnv;
}) {
  return yield* AntigravityInstallation.makeAntigravityInstallation({
    baseDir: input.baseDir,
    releaseAsset: null,
    updateChecksEnabled: Effect.succeed(false),
    validate: () => Effect.void,
  }).pipe(
    Effect.provideService(ChildProcessSpawner.ChildProcessSpawner, input.spawner),
    Effect.provideService(HostProcess.Platform, "linux"),
    Effect.provideService(HostProcess.Architecture, "x64"),
    Effect.provideService(HostProcess.Environment, input.environment),
    Effect.provideService(ModelManifest.ModelManifest, {
      current: Effect.succeed(ModelManifest.BUNDLED_MODEL_MANIFEST),
      refresh: Effect.succeed(ModelManifest.BUNDLED_MODEL_MANIFEST),
      forceRefresh: Effect.succeed(ModelManifest.BUNDLED_MODEL_MANIFEST),
      refreshOnDemand: Effect.succeed(ModelManifest.BUNDLED_MODEL_MANIFEST),
      refreshInBackground: Effect.void,
    }),
    Effect.provideService(
      HttpClient.HttpClient,
      HttpClient.make((request) => Effect.die(`Unexpected HTTP request: ${request.url}`)),
    ),
  );
});

it.layer(Layer.mergeAll(NodeServices.layer, NodeCrypto.layer))(
  "AntigravityInstallation local probe cache hardening",
  (it) => {
    it.effect.skipIf(HostProcess.Platform.defaultValue() === "win32")(
      "keeps native persisted probe cache warm across AppImage scrubbing and in-process env mutations",
      () =>
        Effect.gen(function* () {
          const fs = yield* FileSystem.FileSystem;
          const path = yield* Path.Path;
          const baseDir = yield* fs
            .makeTempDirectoryScoped({ prefix: "t3-agy-env-mutation-" })
            .pipe(Effect.flatMap((directory) => fs.realPath(directory)));
          const binDir = path.join(baseDir, "bin");
          const agyPath = path.join(binDir, "agy");
          yield* fs.makeDirectory(binDir);
          yield* fs.writeFileString(agyPath, "\x7fELF-native-agy", { mode: 0o755 });

          let spawns = 0;
          const spawner = ChildProcessSpawner.make((command) => {
            if (command._tag !== "StandardCommand") return Effect.die("unexpected command");
            spawns += 1;
            const isVersion = command.args[0] === "--version";
            return Effect.succeed(
              ChildProcessSpawner.makeHandle({
                pid: ChildProcessSpawner.ProcessId(1010),
                stdin: Sink.drain,
                stdout: Stream.fromIterable([
                  new TextEncoder().encode(isVersion ? "1.5.30\n" : "acp\n"),
                ]),
                stderr: Stream.empty,
                all: Stream.empty,
                exitCode: Effect.succeed(ChildProcessSpawner.ExitCode(0)),
                exitStatus: Effect.succeed({
                  _tag: "Exited",
                  code: ChildProcessSpawner.ExitCode(0),
                }),
                isRunning: Effect.succeed(false),
                kill: () => Effect.void,
                unref: Effect.succeed(Effect.void),
                getInputFd: () => Sink.drain,
                getOutputFd: () => Stream.empty,
              }),
            );
          });

          // Host starts inside an AppImage runtime; probeBaseEnvironment freezes the scrubbed env.
          const liveHostEnv: NodeJS.ProcessEnv = {
            PATH: binDir,
            HOME: baseDir,
            APPDIR: "/opt/t3code-nightly-bin",
            APPIMAGE: "/opt/t3code-nightly-bin/t3code",
          };
          const driverEnvBeforeMutation: NodeJS.ProcessEnv = { PATH: binDir, HOME: baseDir };
          const first = yield* makeLocalInstallation({
            baseDir,
            spawner,
            environment: liveHostEnv,
          });
          // Simulate @anthropic-ai/claude-agent-sdk & whisper mutating global process.env mid-session.
          liveHostEnv.CLAUDE_AGENT_SDK_VERSION = "0.3.321";
          liveHostEnv.TRANSCRIBE_LIBRARY = "/usr/lib/libwhisper.so";
          expect(yield* first.resolve(undefined, driverEnvBeforeMutation)).toMatchObject({
            source: "path",
            executablePath: agyPath,
            version: "1.5.30",
          });
          expect(spawns).toBe(2);

          // Next boot: global process.env does NOT have volatile SDK vars yet; must HIT disk cache.
          const nextBootHostEnv: NodeJS.ProcessEnv = { PATH: binDir, HOME: baseDir };
          const second = yield* makeLocalInstallation({
            baseDir,
            spawner,
            environment: nextBootHostEnv,
          });
          expect(yield* second.resolve(undefined, { ...nextBootHostEnv })).toMatchObject({
            source: "path",
            executablePath: agyPath,
            version: "1.5.30",
          });
          expect(spawns).toBe(2);

          // Recreating a driver AFTER Claude SDK / whisper mutate process.env must still hit cache.
          const postMutationDriverEnv: NodeJS.ProcessEnv = {
            ...nextBootHostEnv,
            CLAUDE_AGENT_SDK_VERSION: "0.3.321",
            TRANSCRIBE_LIBRARY: "/usr/lib/libwhisper.so",
          };
          expect(yield* second.resolve(undefined, postMutationDriverEnv)).toMatchObject({
            source: "path",
            executablePath: agyPath,
            version: "1.5.30",
          });
          expect(spawns).toBe(2);

          // A copied env whose PATH changed after refreshPathFromLoginShell must still hit cache
          // because the resolved executable path is already part of the probe cache key.
          const postLoginShellPathEnv: NodeJS.ProcessEnv = {
            ...nextBootHostEnv,
            PATH: `${binDir}:/usr/local/bin:/opt/login-shell/bin`,
          };
          expect(yield* second.resolve(undefined, postLoginShellPathEnv)).toMatchObject({
            source: "path",
            executablePath: agyPath,
            version: "1.5.30",
          });
          expect(spawns).toBe(2);

          // Non-AppImage builds pass liveHostEnv directly (env === environment); late mutations
          // on liveHostEnv must still short-circuit envHash to null and hit cache.
          nextBootHostEnv.UNRELATED_LATE_RUNTIME_VAR = "1";
          expect(yield* second.resolve(undefined, nextBootHostEnv)).toMatchObject({
            source: "path",
            executablePath: agyPath,
            version: "1.5.30",
          });
          expect(spawns).toBe(2);

          // A genuine per-instance env override still separates the probe cache key.
          expect(
            yield* second.resolve(undefined, {
              ...nextBootHostEnv,
              CUSTOM_PROBE_OVERRIDE: "1",
            }),
          ).toMatchObject({
            source: "path",
            executablePath: agyPath,
            version: "1.5.30",
          });
          expect(spawns).toBe(4);
        }),
    );
  },
);
