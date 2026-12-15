import * as NodeCrypto from "@effect/platform-node/NodeCrypto";
import * as NodeServices from "@effect/platform-node/NodeServices";
import { assert, describe, it } from "@effect/vitest";
import {
  DEFAULT_SERVER_SETTINGS,
  ProviderInstanceId,
  type ServerProviderUsageLimits,
} from "@t3tools/contracts";
import * as IdAllocator from "@t3tools/provider-core/server/IdAllocator";
import * as McpProviderSessions from "@t3tools/provider-core/server/McpProviderSessions";
import * as ProviderEventLoggers from "@t3tools/provider-core/server/ProviderEventLoggers";
import * as ProviderLatestVersions from "@t3tools/provider-core/server/ProviderLatestVersions";
import * as TestProviderHost from "@t3tools/provider-testing/TestProviderHost";
import * as Deferred from "effect/Deferred";
import * as Duration from "effect/Duration";
import * as Effect from "effect/Effect";
import * as Fiber from "effect/Fiber";
import * as Layer from "effect/Layer";
import * as Stream from "effect/Stream";
import * as TestClock from "effect/testing/TestClock";
import * as HttpClient from "effect/http/HttpClient";
import * as HttpClientRequest from "effect/http/HttpClientRequest";
import * as HttpClientResponse from "effect/http/HttpClientResponse";

import * as OpenCodeRuntime from "./OpenCodeRuntime.ts";
import { OpenCodeDriver } from "./driver.ts";
import { loadOpenCode2DirectoryCatalog } from "./openCode2Catalog.ts";
import { OPENCODE_2_RESPONSES } from "./probeResponses.fixture.ts";
import * as OpenCode2Client from "./v2/OpenCode2Client.ts";
import { isServerUsageTimeout, readServerUsageLimits } from "./v2/usageLimits.ts";

const MODELS_BODY = `{"location":{"directory":"/project"},"data":[{"id":"step-5-preview-free","modelID":"step-5-preview-free","providerID":"opencode-go","name":"Step 5 Preview Free","compatibility":{"reasoningField":"reasoning_content"},"package":"@opencode/ai/providers/openai-compatible","settings":{"apiKey":"sk-demo-not-real","baseURL":"http://127.0.0.1:48990/v1","provider":"opencode-go"},"capabilities":{"tools":true,"input":["text","image","video"],"output":["text"]},"variants":[{"id":"low","settings":{"reasoningEffort":"low"}}],"time":{"released":1789516800000},"cost":[{"input":0,"output":0,"cache":{"read":0,"write":0}}],"status":"active","enabled":true,"limit":{"context":1000000,"input":1000000,"output":65536}}]}`;

const PROVIDERS_BODY = `{"location":{"directory":"/project"},"data":[{"id":"opencode-go","integrationID":"opencode-go","name":"OpenCode Go","activation":"enabled","package":"@opencode/ai/providers/openai-compatible","settings":{"apiKey":"sk-demo-not-real","baseURL":"http://127.0.0.1:48990/v1","provider":"opencode-go"}}]}`;

const layerServerReplying = (bodies: Readonly<Record<string, string | Effect.Effect<string>>>) =>
  Layer.succeed(
    HttpClient.HttpClient,
    HttpClient.make((request) =>
      Effect.gen(function* () {
        const path = new URL(request.url).pathname;
        const recorded = bodies[path];
        const body = Effect.isEffect(recorded) ? yield* recorded : recorded;
        return HttpClientResponse.fromWeb(
          request,
          new Response(body ?? '{"_tag":"NotFoundError","message":"not recorded"}', {
            status: body === undefined ? 404 : 200,
            headers: { "content-type": "application/json" },
          }),
        );
      }),
    ),
  );

const openCode2Runtime = {
  runOpenCodeCommand: () => Effect.succeed({ stdout: "opencode v2.0.18\n", stderr: "", code: 0 }),
  startOpenCodeServerProcess: ({
    verify,
  }: Parameters<OpenCodeRuntime.OpenCodeRuntime["Service"]["startOpenCodeServerProcess"]>[0]) =>
    Effect.gen(function* () {
      const url = "http://127.0.0.1:4096";
      const version = verify ? yield* verify(url) : "2.0.18";
      return { url, version, isRunning: Effect.succeed(true), exitCode: Effect.never };
    }),
  connectToOpenCodeServer: () => Effect.die("unexpected 1.x connect"),
} as unknown as OpenCodeRuntime.OpenCodeRuntime["Service"];

const driverLayer = Layer.mergeAll(
  IdAllocator.layer,
  McpProviderSessions.layer,
  ProviderLatestVersions.layer,
  TestProviderHost.layer({
    settings: { ...DEFAULT_SERVER_SETTINGS, enableProviderUpdateChecks: false },
  }),
  Layer.succeed(
    ProviderEventLoggers.ProviderEventLoggers,
    ProviderEventLoggers.NoOpProviderEventLoggers,
  ),
  Layer.succeed(OpenCodeRuntime.OpenCodeRuntime, openCode2Runtime),
).pipe(Layer.provideMerge(Layer.mergeAll(NodeServices.layer, NodeCrypto.layer)));

describe("OpenCode cold-start local hardening", () => {
  it("exposes only the summary line from OpenCodeRuntimeError.message", () => {
    const err = new OpenCodeRuntime.OpenCodeRuntimeError({
      operation: "startOpenCodeServerProcess",
      detail:
        "OpenCode server exited before startup completed (code: 1).\n\nstderr:\nENOENT: plugin missing",
    });
    assert.strictEqual(err.message, "OpenCode server exited before startup completed (code: 1).");

    const blank = new OpenCodeRuntime.OpenCodeRuntimeError({
      operation: "model.list",
      detail: "   \nstderr: noisy dump",
    });
    assert.strictEqual(blank.message, "model.list");
  });

  it.effect("honors T3CODE_OPENCODE_PROBE_TIMEOUT_MS for slow /api/provider reads", () =>
    Effect.gen(function* () {
      const slowProviders = Effect.as(Effect.sleep("5 seconds"), PROVIDERS_BODY);
      const fiber = yield* Effect.gen(function* () {
        const opencode = yield* OpenCode2Client.OpenCode2Client;
        const { client } = yield* opencode.connect({
          baseUrl: "http://127.0.0.1:4096",
          password: "secret",
        });
        return yield* loadOpenCode2DirectoryCatalog(client, "/project", {
          T3CODE_OPENCODE_PROBE_TIMEOUT_MS: "15000",
        });
      }).pipe(
        Effect.provide(
          OpenCode2Client.layer.pipe(
            Layer.provide(
              layerServerReplying({ "/api/model": MODELS_BODY, "/api/provider": slowProviders }),
            ),
          ),
        ),
        Effect.forkChild,
      );
      yield* TestClock.adjust("5 seconds");
      const models = yield* Fiber.join(fiber);
      assert.strictEqual(models[0]?.providerName, "OpenCode Go");
    }),
  );

  it.effect(
    "tags only genuine readServerUsageLimits timeouts via WeakSet and caps overrides at 20s",
    () =>
      Effect.gen(function* () {
        assert.strictEqual(isServerUsageTimeout(undefined), false);
        const spoofed: ServerProviderUsageLimits = {
          checkedAt: "2026-12-14T00:00:00.000Z",
          windows: [],
          unavailable: {
            reason: "probeFailed",
            message: "OpenCode workspace usage request timed out.",
          },
        };
        assert.strictEqual(isServerUsageTimeout(spoofed), false);

        const started = yield* Deferred.make<void>();
        const hanging = Layer.succeed(
          HttpClient.HttpClient,
          HttpClient.mapRequest(
            HttpClient.make(() =>
              Deferred.succeed(started, undefined).pipe(Effect.andThen(Effect.never)),
            ),
            HttpClientRequest.prependUrl("http://127.0.0.1:4096"),
          ),
        );
        const fiber = yield* readServerUsageLimits("/work", {
          T3CODE_OPENCODE_PROBE_TIMEOUT_MS: "60000",
        }).pipe(Effect.provide(hanging), Effect.forkChild);
        yield* Deferred.await(started);
        yield* TestClock.adjust(Duration.millis(20_000 - 1));
        assert.isUndefined(fiber.pollUnsafe());
        yield* TestClock.adjust(Duration.millis(1));
        const timedOut = yield* Fiber.join(fiber);
        assert.strictEqual(isServerUsageTimeout(timedOut), true);
        assert.strictEqual(
          timedOut?.unavailable?.message,
          "OpenCode workspace usage request timed out.",
        );
      }),
  );

  it.layer(driverLayer)("OpenCodeDriver workspace usage fallback & retention", (it) => {
    it.effect.each([
      {
        name: "falls back to Go key when workspace usage times out and usageAccess is true",
        serverBehavior: "timeout" as const,
        usageAccess: true,
        expectGoFallback: true,
        expectMessage: undefined,
      },
      {
        name: "keeps timeout error when usageAccess is false instead of showing access prompt",
        serverBehavior: "timeout" as const,
        usageAccess: false,
        expectGoFallback: false,
        expectMessage: "OpenCode workspace usage request timed out.",
      },
      {
        name: "preserves HTTP 401 Console error message without falling back to Go key",
        serverBehavior: "http401" as const,
        usageAccess: true,
        expectGoFallback: false,
        expectMessage: "Console session expired.",
      },
      {
        name: "reports generic probe failure instead of timeout on malformed 200 usage body",
        serverBehavior: "malformed" as const,
        usageAccess: true,
        expectGoFallback: false,
        expectMessage: "OpenCode could not read workspace usage.",
      },
    ])("$name", ({ serverBehavior, usageAccess, expectGoFallback, expectMessage }) =>
      Effect.gen(function* () {
        let goUsageReads = 0;
        const usageStarted = yield* Deferred.make<void>();
        const server = HttpClient.make((request) => {
          if (request.url === "https://opencode.ai/zen/go/v1/usage") {
            goUsageReads += 1;
            const window = { percent: 25, resetsAt: "2026-11-01T00:00:00.000Z" };
            return Effect.succeed(
              HttpClientResponse.fromWeb(
                request,
                Response.json({ usage: { rolling: window, weekly: window, monthly: window } }),
              ),
            );
          }
          const path = new URL(request.url).pathname;
          if (path === "/api/experimental/usage/limits") {
            if (serverBehavior === "timeout") {
              return Deferred.succeed(usageStarted, undefined).pipe(Effect.andThen(Effect.never));
            }
            if (serverBehavior === "malformed") {
              return Deferred.succeed(usageStarted, undefined).pipe(
                Effect.as(
                  HttpClientResponse.fromWeb(
                    request,
                    new Response('{"unexpected":true}', {
                      status: 200,
                      headers: { "content-type": "application/json" },
                    }),
                  ),
                ),
              );
            }
            return Deferred.succeed(usageStarted, undefined).pipe(
              Effect.as(
                HttpClientResponse.fromWeb(
                  request,
                  Response.json({ message: "Console session expired." }, { status: 401 }),
                ),
              ),
            );
          }
          const body =
            path === "/api/info"
              ? JSON.parse(OPENCODE_2_RESPONSES["/api/info"].body)
              : { location: { directory: "/work" }, data: [] };
          return Effect.succeed(HttpClientResponse.fromWeb(request, Response.json(body)));
        });
        const instance = yield* OpenCodeDriver.create({
          instanceId: ProviderInstanceId.make("opencode-usage-fallback"),
          usageAccess: Effect.succeed(usageAccess),
          displayName: undefined,
          environment: [
            {
              name: "OPENCODE_AUTH_CONTENT",
              sensitive: true,
              value: JSON.stringify({ "opencode-go": { type: "api", key: "test-go-key" } }),
            },
            { name: "OPENCODE_API_KEY", sensitive: true, value: "" },
          ],
          enabled: true,
          config: OpenCodeDriver.defaultConfig(),
        }).pipe(
          Effect.provide(
            TestProviderHost.layer({
              settings: { ...DEFAULT_SERVER_SETTINGS, enableProviderUpdateChecks: false },
            }),
          ),
          Effect.provideService(HttpClient.HttpClient, server),
        );
        const initial = yield* instance.snapshot.streamChanges.pipe(
          Stream.filter((entry) => entry.usageLimits !== undefined),
          Stream.take(1),
          Stream.runCollect,
          Effect.forkChild,
        );
        yield* Deferred.await(usageStarted);
        yield* TestClock.adjust("6 seconds");
        const [snapshot] = Array.from(yield* Fiber.join(initial));
        if (expectGoFallback) {
          assert.strictEqual(snapshot?.usageLimits?.unavailable, undefined);
          assert.strictEqual(snapshot?.usageLimits?.windows.length, 3);
          assert.strictEqual(goUsageReads, 1);
        } else {
          assert.strictEqual(snapshot?.usageLimits?.needsUsageAccess, undefined);
          assert.strictEqual(snapshot?.usageLimits?.unavailable?.reason, "probeFailed");
          assert.strictEqual(snapshot?.usageLimits?.unavailable?.message, expectMessage);
          assert.strictEqual(goUsageReads, 0);
        }
      }).pipe(Effect.scoped, Effect.provide(TestClock.layer())),
    );

    it.effect(
      "retains previously published workspace limits instead of falling back to the local Go key on a later timeout",
      () =>
        Effect.gen(function* () {
          let goUsageReads = 0;
          let timeoutUsageReads = false;
          let workspacePercent = 88;
          let usageStarted = yield* Deferred.make<void>();
          const goWindow = { percent: 25, resetsAt: "2026-11-01T00:00:00.000Z" };
          const server = HttpClient.make((request) => {
            if (request.url === "https://opencode.ai/zen/go/v1/usage") {
              goUsageReads += 1;
              return Effect.succeed(
                HttpClientResponse.fromWeb(
                  request,
                  Response.json({
                    usage: { rolling: goWindow, weekly: goWindow, monthly: goWindow },
                  }),
                ),
              );
            }
            const path = new URL(request.url).pathname;
            if (path === "/api/experimental/usage/limits") {
              return Deferred.succeed(usageStarted, undefined).pipe(
                Effect.andThen(
                  timeoutUsageReads
                    ? Effect.never
                    : Effect.sync(() => {
                        const workspaceMeter = {
                          percent: workspacePercent,
                          limited: false,
                          resetsAt: Date.parse("2026-12-07T00:00:00Z"),
                        };
                        return HttpClientResponse.fromWeb(
                          request,
                          Response.json({
                            location: { directory: "/work" },
                            data: {
                              workspace: {
                                id: "ws_live",
                                name: "Workspace",
                                usageURL: "https://opencode.ai/console",
                              },
                              go: {
                                rolling: workspaceMeter,
                                weekly: workspaceMeter,
                                monthly: workspaceMeter,
                              },
                              budgets: [],
                            },
                          }),
                        );
                      }),
                ),
              );
            }
            const body =
              path === "/api/info"
                ? JSON.parse(OPENCODE_2_RESPONSES["/api/info"].body)
                : { location: { directory: "/work" }, data: [] };
            return Effect.succeed(HttpClientResponse.fromWeb(request, Response.json(body)));
          });
          const instance = yield* OpenCodeDriver.create({
            instanceId: ProviderInstanceId.make("opencode-retain-workspace-limits"),
            usageAccess: Effect.succeed(true),
            displayName: undefined,
            environment: [
              {
                name: "OPENCODE_AUTH_CONTENT",
                sensitive: true,
                value: JSON.stringify({ "opencode-go": { type: "api", key: "test-go-key" } }),
              },
              { name: "OPENCODE_API_KEY", sensitive: true, value: "" },
            ],
            enabled: true,
            config: OpenCodeDriver.defaultConfig(),
          }).pipe(
            Effect.provide(
              TestProviderHost.layer({
                settings: { ...DEFAULT_SERVER_SETTINGS, enableProviderUpdateChecks: false },
              }),
            ),
            Effect.provideService(HttpClient.HttpClient, server),
          );
          const initial = yield* instance.snapshot.streamChanges.pipe(
            Stream.filter((entry) => (entry.usageLimits?.windows.length ?? 0) > 0),
            Stream.take(1),
            Stream.runCollect,
            Effect.forkChild,
          );
          yield* TestClock.adjust("5 seconds");
          const [firstSnapshot] = Array.from(yield* Fiber.join(initial));
          assert.strictEqual(firstSnapshot?.usageLimits?.windows[0]?.usedPercent, 88);
          assert.strictEqual(goUsageReads, 0);

          usageStarted = yield* Deferred.make<void>();
          timeoutUsageReads = true;
          const refreshFiber = yield* instance.snapshot.refresh.pipe(Effect.forkChild);
          yield* Deferred.await(usageStarted);
          yield* TestClock.adjust("6 seconds");
          yield* Fiber.join(refreshFiber);

          const afterTimeout = yield* instance.snapshot.getSnapshot;
          assert.strictEqual(goUsageReads, 0);
          assert.strictEqual(afterTimeout.usageLimits?.windows[0]?.usedPercent, 88);

          // Once workspace limits recover to a new reading, subsequent timeouts keep the newer reading.
          usageStarted = yield* Deferred.make<void>();
          timeoutUsageReads = false;
          workspacePercent = 42;
          const recoveryRefresh = yield* instance.snapshot.refresh.pipe(Effect.forkChild);
          yield* Deferred.await(usageStarted);
          yield* TestClock.adjust("6 seconds");
          yield* Fiber.join(recoveryRefresh);
          assert.strictEqual(
            (yield* instance.snapshot.getSnapshot).usageLimits?.windows[0]?.usedPercent,
            42,
          );

          usageStarted = yield* Deferred.make<void>();
          timeoutUsageReads = true;
          const secondRefresh = yield* instance.snapshot.refresh.pipe(Effect.forkChild);
          yield* Deferred.await(usageStarted);
          yield* TestClock.adjust("6 seconds");
          yield* Fiber.join(secondRefresh);
          assert.strictEqual(goUsageReads, 0);
          assert.strictEqual(
            (yield* instance.snapshot.getSnapshot).usageLimits?.windows[0]?.usedPercent,
            42,
          );
        }).pipe(Effect.scoped, Effect.provide(TestClock.layer())),
    );
  });
});
