import { sha256 } from "@noble/hashes/sha2";
import * as NodeCrypto from "@effect/platform-node/NodeCrypto";
import * as NodeServices from "@effect/platform-node/NodeServices";
import { describe, expect, it } from "@effect/vitest";
import * as ConfigProvider from "effect/ConfigProvider";
import * as Deferred from "effect/Deferred";
import * as Effect from "effect/Effect";
import * as Fiber from "effect/Fiber";
import * as Hex from "effect/encoding/Hex";
import * as FileSystem from "effect/FileSystem";
import * as Layer from "effect/Layer";
import * as Sink from "effect/Sink";
import * as Stream from "effect/Stream";
import * as TestClock from "effect/testing/TestClock";
import { HttpClient, HttpClientResponse } from "effect/http";
import { ChildProcessSpawner } from "effect/process";

import * as HostProcess from "./HostProcess.ts";
import * as RelayClient from "./relayClient.ts";

const windowsHost = HostProcess.Platform.defaultValue() === "win32";

function makeHandle(exitCode = 0, output = "") {
  const stdout = output ? Stream.make(new TextEncoder().encode(output)) : Stream.empty;
  return ChildProcessSpawner.makeHandle({
    pid: ChildProcessSpawner.ProcessId(100),
    exitCode: Effect.succeed(ChildProcessSpawner.ExitCode(exitCode)),
    exitStatus: Effect.succeed({ _tag: "Exited", code: ChildProcessSpawner.ExitCode(exitCode) }),
    isRunning: Effect.succeed(false),
    kill: () => Effect.void,
    unref: Effect.succeed(Effect.void),
    stdin: Sink.drain,
    stdout,
    stderr: Stream.empty,
    all: stdout,
    getInputFd: () => Sink.drain,
    getOutputFd: () => Stream.empty,
  });
}

const writeExecutable = (filePath: string, contents = "cloudflared") =>
  Effect.gen(function* () {
    const fileSystem = yield* FileSystem.FileSystem;
    yield* fileSystem.makeDirectory(filePath.slice(0, filePath.lastIndexOf("/")), {
      recursive: true,
    });
    yield* fileSystem.writeFileString(filePath, contents);
    yield* fileSystem.chmod(filePath, 0o755);
  });

const managedPathFor = (baseDir: string, version: string) =>
  `${baseDir}/tools/cloudflared/${version}/linux-x64/cloudflared`;

const testBinary = new TextEncoder().encode("test-cloudflared-binary");
const testReleaseAsset = {
  url: "https://example.test/cloudflared",
  sha256: Hex.encode(sha256(testBinary)),
  archive: "binary",
} as const;

const layerInstallRuntime = Layer.mergeAll(
  NodeServices.layer,
  NodeCrypto.layer,
  Layer.succeed(
    HttpClient.HttpClient,
    HttpClient.make((request) =>
      Effect.succeed(
        HttpClientResponse.fromWeb(request, new Response(testBinary.buffer as ArrayBuffer)),
      ),
    ),
  ),
  Layer.succeed(HostProcess.Platform, "linux"),
  Layer.succeed(HostProcess.Architecture, "x64"),
  Layer.succeed(HostProcess.Environment, { PATH: "" }),
  ConfigProvider.layer(ConfigProvider.fromEnv({ env: { PATH: "" } })),
);

describe("RelayClient cold-start local hardening", () => {
  it("resolves T3CODE_RELAY_PROBE_TIMEOUT_MS only when extending above the default", () => {
    for (const defaultMs of [10_000, 120_000] as const) {
      expect(RelayClient.resolveRelayProbeTimeoutMs(defaultMs, {})).toBe(defaultMs);
      expect(
        RelayClient.resolveRelayProbeTimeoutMs(defaultMs, {
          T3CODE_RELAY_PROBE_TIMEOUT_MS: String(defaultMs + 1),
        }),
      ).toBe(defaultMs + 1);
      expect(
        RelayClient.resolveRelayProbeTimeoutMs(defaultMs, {
          T3CODE_RELAY_PROBE_TIMEOUT_MS: "2147483647",
        }),
      ).toBe(2_147_483_647);
      for (const bad of [
        "",
        "   ",
        "0",
        "-5",
        "NaN",
        "Infinity",
        "abc",
        "15000.5",
        "2147483648",
        String(defaultMs),
        String(defaultMs - 1),
      ]) {
        const resolved = RelayClient.resolveRelayProbeTimeoutMs(defaultMs, {
          T3CODE_RELAY_PROBE_TIMEOUT_MS: bad,
        });
        expect(resolved).toBe(defaultMs);
        expect(resolved).toBeGreaterThanOrEqual(defaultMs);
      }
    }
  });

  it.effect.skipIf(windowsHost)(
    "extends cloudflared version probe deadline per call when T3CODE_RELAY_PROBE_TIMEOUT_MS is set",
    () =>
      Effect.gen(function* () {
        const fileSystem = yield* FileSystem.FileSystem;
        const baseDir = yield* fileSystem.makeTempDirectoryScoped({
          prefix: "t3-cloudflared-local-test-",
        });
        const managedPath = managedPathFor(baseDir, RelayClient.CLOUDFLARED_VERSION);
        yield* writeExecutable(managedPath);
        let probing = yield* Deferred.make<void>();
        const manager = yield* RelayClient.makeCloudflaredRelayClient({
          baseDir,
          releaseAsset: testReleaseAsset,
        }).pipe(
          Effect.provideService(
            ChildProcessSpawner.ChildProcessSpawner,
            ChildProcessSpawner.make(() =>
              Deferred.succeed(probing, undefined).pipe(
                Effect.andThen(Effect.sleep("15 seconds")),
                Effect.as(
                  makeHandle(
                    0,
                    `cloudflared version ${RelayClient.CLOUDFLARED_VERSION} (built 2026-01-01-00:00 UTC)\n`,
                  ),
                ),
              ),
            ),
          ),
        );

        const defaultResolve = yield* manager.resolve.pipe(Effect.forkChild);
        yield* Deferred.await(probing);
        yield* TestClock.adjust("15 seconds");
        expect(yield* Fiber.join(defaultResolve)).toMatchObject({
          status: "missing",
          version: RelayClient.CLOUDFLARED_VERSION,
        });

        probing = yield* Deferred.make<void>();
        const extendedResolve = yield* manager.resolve.pipe(
          Effect.provideService(HostProcess.Environment, {
            PATH: "",
            T3CODE_RELAY_PROBE_TIMEOUT_MS: "25000",
          }),
          Effect.forkChild,
        );
        yield* Deferred.await(probing);
        yield* TestClock.adjust("15 seconds");
        expect(yield* Fiber.join(extendedResolve)).toMatchObject({
          status: "available",
          executablePath: managedPath,
          source: "managed",
          version: RelayClient.CLOUDFLARED_VERSION,
        });
      }).pipe(Effect.scoped, Effect.provide(layerInstallRuntime)),
  );
});
