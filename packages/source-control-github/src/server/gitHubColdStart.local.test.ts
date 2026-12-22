import * as NodeCrypto from "@effect/platform-node/NodeCrypto";
import { afterEach, assert, beforeEach, describe, expect, it, vi } from "@effect/vitest";
import { DEFAULT_SERVER_SETTINGS, SourceControlProviderKind } from "@t3tools/contracts";
import * as HostProcess from "@t3tools/shared/HostProcess";
import { applyServerSettingsPatch } from "@t3tools/shared/serverSettings";
import { SpawnExecutableResolution } from "@t3tools/shared/shell";
import {
  probeSourceControlProvider,
  refineUnknownRemoteProvider,
  resolveSourceControlProbeTimeoutMs,
  type SourceControlCliDiscoverySpec,
} from "@t3tools/source-control-core/server/discovery";
import type * as SourceControlHost from "@t3tools/source-control-core/server/SourceControlHost";
import * as TestSourceControlHost from "@t3tools/source-control-testing/TestSourceControlHost";
import * as Effect from "effect/Effect";
import * as FileSystem from "effect/FileSystem";
import * as Layer from "effect/Layer";
import * as Option from "effect/Option";
import * as Redacted from "effect/Redacted";
import { HttpClient, HttpClientRequest, HttpClientResponse } from "effect/http";
import { ChildProcessSpawner } from "effect/process";

import * as GitHubCredentials from "./GitHubCredentials.ts";
import * as GitHubHttpClient from "./GitHubHttpClient.ts";

const TOKEN_VARIABLES = [
  "GH_TOKEN",
  "GITHUB_TOKEN",
  "GH_ENTERPRISE_TOKEN",
  "GITHUB_ENTERPRISE_TOKEN",
] as const;

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });

function credentialsHarness(environment: NodeJS.ProcessEnv) {
  const timeouts: Array<{ readonly operation: string; readonly timeoutMs: number | undefined }> =
    [];
  const run: SourceControlHost.SourceControlHost["Service"]["process"]["run"] = (input) =>
    Effect.sync(() => {
      timeouts.push({ operation: input.operation, timeoutMs: input.timeoutMs });
      if (input.args[0] === "config") {
        return {
          exitCode: ChildProcessSpawner.ExitCode(0),
          stdout: "personal\n",
          stderr: "",
          stdoutTruncated: false,
          stderrTruncated: false,
        };
      }
      return {
        exitCode: ChildProcessSpawner.ExitCode(0),
        stdout: "active-token\n",
        stderr: "",
        stdoutTruncated: false,
        stderrTruncated: false,
      };
    });
  const layer = GitHubCredentials.layer.pipe(
    Layer.provide(Layer.succeed(HostProcess.Environment, environment)),
    Layer.provideMerge(
      TestSourceControlHost.layer({
        settings: applyServerSettingsPatch(DEFAULT_SERVER_SETTINGS, {
          sourceControlHosts: { github: { hosts: {}, tokens: {} } },
        }),
        process: { run },
      }),
    ),
    Layer.provide(NodeCrypto.layer),
    Layer.provide(FileSystem.layerNoop({})),
    Layer.provide(
      Layer.succeed(
        HttpClient.HttpClient,
        HttpClient.make((request) => Effect.die(`Unexpected request to ${request.url}`)),
      ),
    ),
  );
  return { layer, timeouts };
}

describe("GitHub / source-control cold-start local hardening", () => {
  beforeEach(() => {
    for (const name of TOKEN_VARIABLES) vi.stubEnv(name, "");
  });
  afterEach(() => {
    vi.unstubAllEnvs();
  });

  it("extends source-control CLI timeouts via T3CODE_SOURCE_CONTROL_PROBE_TIMEOUT_MS without shortening", () => {
    for (const defaultMs of [3_000, 5_000, 10_000] as const) {
      assert.strictEqual(resolveSourceControlProbeTimeoutMs(defaultMs, {}), defaultMs);
      assert.strictEqual(
        resolveSourceControlProbeTimeoutMs(defaultMs, {
          T3CODE_SOURCE_CONTROL_PROBE_TIMEOUT_MS: String(defaultMs + 1),
        }),
        defaultMs + 1,
      );
      assert.strictEqual(
        resolveSourceControlProbeTimeoutMs(defaultMs, {
          T3CODE_SOURCE_CONTROL_PROBE_TIMEOUT_MS: "2147483647",
        }),
        2_147_483_647,
      );
      for (const bad of [
        "",
        "   ",
        "0",
        "-5",
        "NaN",
        "Infinity",
        "abc",
        "5000.5",
        "2147483648",
        String(defaultMs),
        String(defaultMs - 1),
      ]) {
        const resolved = resolveSourceControlProbeTimeoutMs(defaultMs, {
          T3CODE_SOURCE_CONTROL_PROBE_TIMEOUT_MS: bad,
        });
        assert.strictEqual(resolved, defaultMs);
        assert.isAtLeast(resolved, defaultMs);
      }
    }
  });

  it.effect.each([
    { label: "default", env: {}, expectedTimeoutMs: 5_000 },
    {
      label: "extended",
      env: { T3CODE_SOURCE_CONTROL_PROBE_TIMEOUT_MS: "60000" },
      expectedTimeoutMs: 60_000,
    },
    {
      label: "non-shortening",
      env: { T3CODE_SOURCE_CONTROL_PROBE_TIMEOUT_MS: "2000" },
      expectedTimeoutMs: 5_000,
    },
  ] as const)(
    "propagates uncapped T3CODE_SOURCE_CONTROL_PROBE_TIMEOUT_MS to CLI discovery probes ($label)",
    ({ env, expectedTimeoutMs }) =>
      Effect.gen(function* () {
        const recorded: Array<{
          readonly operation: string;
          readonly timeoutMs: number | undefined;
        }> = [];
        const spec: SourceControlCliDiscoverySpec = {
          type: "cli",
          kind: SourceControlProviderKind.make("github"),
          label: "GitHub",
          installHint: "install gh",
          executable: "gh",
          versionArgs: ["--version"],
          authArgs: ["auth", "status"],
          parseAuth: () => ({
            status: "authenticated",
            account: Option.none(),
            host: Option.none(),
            detail: Option.none(),
          }),
        };
        const process: SourceControlHost.SourceControlHost["Service"]["process"] = {
          run: (input) =>
            Effect.sync(() => {
              recorded.push({ operation: input.operation, timeoutMs: input.timeoutMs });
              return TestSourceControlHost.processOutput("gh version 2.60.0\n");
            }),
        };
        const item = yield* probeSourceControlProvider({ spec, process, cwd: "/repo" }).pipe(
          Effect.provideService(HostProcess.Environment, env),
          Effect.provideService(SpawnExecutableResolution, () => "/usr/bin/gh"),
        );
        expect(item.status).toBe("available");
        expect(recorded).toEqual([
          { operation: "source-control.discovery.probe", timeoutMs: expectedTimeoutMs },
          { operation: "source-control.discovery.auth", timeoutMs: expectedTimeoutMs },
        ]);
      }),
  );

  it.effect.each([
    { label: "default", env: {}, expectedTimeoutMs: 5_000 },
    {
      label: "extended",
      env: { T3CODE_SOURCE_CONTROL_PROBE_TIMEOUT_MS: "60000" },
      expectedTimeoutMs: 60_000,
    },
    {
      label: "non-shortening",
      env: { T3CODE_SOURCE_CONTROL_PROBE_TIMEOUT_MS: "2000" },
      expectedTimeoutMs: 5_000,
    },
  ] as const)(
    "propagates uncapped T3CODE_SOURCE_CONTROL_PROBE_TIMEOUT_MS to unknown-remote refinement probes ($label)",
    ({ env, expectedTimeoutMs }) =>
      Effect.gen(function* () {
        const recorded: Array<{
          readonly operation: string;
          readonly timeoutMs: number | undefined;
        }> = [];
        const claimed = {
          kind: SourceControlProviderKind.make("github"),
          name: "GitHub Self-Hosted",
          baseUrl: "https://code.example.test",
        };
        const spec: SourceControlCliDiscoverySpec = {
          type: "cli",
          kind: SourceControlProviderKind.make("github"),
          label: "GitHub",
          installHint: "install gh",
          executable: "gh",
          versionArgs: ["--version"],
          authArgs: ["auth", "status"],
          parseAuth: () => ({
            status: "authenticated",
            account: Option.none(),
            host: Option.none(),
            detail: Option.none(),
          }),
          refineUnknownRemote: () => claimed,
        };
        const process: SourceControlHost.SourceControlHost["Service"]["process"] = {
          run: (input) =>
            Effect.sync(() => {
              recorded.push({ operation: input.operation, timeoutMs: input.timeoutMs });
              return TestSourceControlHost.processOutput("Logged in to code.example.test\n");
            }),
        };
        const verdict = yield* refineUnknownRemoteProvider({
          specs: [spec],
          process,
          cwd: "/repo",
          context: {
            provider: {
              kind: SourceControlProviderKind.make("unknown"),
              name: "Unknown",
              baseUrl: "https://code.example.test",
            },
            remoteName: "origin",
            remoteUrl: "git@code.example.test:team/project.git",
          },
        }).pipe(
          Effect.provideService(HostProcess.Environment, env),
          Effect.provideService(SpawnExecutableResolution, () => "/usr/bin/gh"),
        );
        expect(verdict).toEqual({ provider: claimed, settled: true });
        expect(recorded).toEqual([
          {
            operation: "source-control.discovery.refine-unknown-remote",
            timeoutMs: expectedTimeoutMs,
          },
        ]);
      }),
  );

  it.effect.each([
    {
      label: "default",
      environment: {},
      expectedActiveTimeoutMs: 3_000,
      expectedGetTimeoutMs: 10_000,
    },
    {
      label: "extended",
      environment: { T3CODE_SOURCE_CONTROL_PROBE_TIMEOUT_MS: "60000" },
      expectedActiveTimeoutMs: 60_000,
      expectedGetTimeoutMs: 60_000,
    },
    {
      label: "non-shortening",
      environment: { T3CODE_SOURCE_CONTROL_PROBE_TIMEOUT_MS: "5000" },
      expectedActiveTimeoutMs: 5_000,
      expectedGetTimeoutMs: 10_000,
    },
  ] as const)(
    "honors T3CODE_SOURCE_CONTROL_PROBE_TIMEOUT_MS without a 20s cap on activeAccount/get ($label)",
    ({ environment, expectedActiveTimeoutMs, expectedGetTimeoutMs }) => {
      const { layer, timeouts } = credentialsHarness(environment);
      return Effect.gen(function* () {
        const credentials = yield* GitHubCredentials.GitHubCredentials;
        const credential = yield* credentials.get("github.com");
        expect(Redacted.value(credential.token)).toBe("active-token");
        expect(credential.account).toBe("personal");
        expect(timeouts).toEqual([
          { operation: "GitHubCredentials.activeAccount", timeoutMs: expectedActiveTimeoutMs },
          { operation: "GitHubCredentials.get", timeoutMs: expectedGetTimeoutMs },
          { operation: "GitHubCredentials.activeAccount", timeoutMs: expectedActiveTimeoutMs },
        ]);
      }).pipe(Effect.provide(layer));
    },
  );

  it.effect.each([
    { label: "default", env: {}, expectedTimeoutMs: 10_000 },
    {
      label: "extended",
      env: { T3CODE_SOURCE_CONTROL_PROBE_TIMEOUT_MS: "60000" },
      expectedTimeoutMs: 60_000,
    },
    {
      label: "non-shortening",
      env: { T3CODE_SOURCE_CONTROL_PROBE_TIMEOUT_MS: "5000" },
      expectedTimeoutMs: 10_000,
    },
  ] as const)(
    "honors T3CODE_SOURCE_CONTROL_PROBE_TIMEOUT_MS without a 20s cap on gh config ($label)",
    ({ env, expectedTimeoutMs }) => {
      const recordedTimeouts: Array<number | undefined> = [];
      const fallback = Layer.succeed(
        HttpClient.HttpClient,
        HttpClient.make((request) =>
          Effect.succeed(HttpClientResponse.fromWeb(request, json({ login: "ok" }))),
        ),
      );
      const host = TestSourceControlHost.layer({
        process: {
          run: (input) => {
            recordedTimeouts.push(input.timeoutMs);
            return Effect.succeed(TestSourceControlHost.processOutput("\n"));
          },
        },
      });
      return Effect.gen(function* () {
        const api = yield* HttpClient.HttpClient;
        yield* api.execute(HttpClientRequest.get("https://api.github.com/user"));
        expect(recordedTimeouts).toEqual([expectedTimeoutMs]);
      }).pipe(
        Effect.provide(
          GitHubHttpClient.layer.pipe(
            Layer.provide(Layer.succeed(HostProcess.Environment, env)),
            Layer.provide(Layer.merge(host, fallback)),
          ),
        ),
      );
    },
  );
});
