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
import { workspaceUsage } from "@t3tools/provider-core/server/usageLimits";
import * as TestProviderHost from "@t3tools/provider-testing/TestProviderHost";
import * as Deferred from "effect/Deferred";
import * as Duration from "effect/Duration";
import * as Effect from "effect/Effect";
import * as Fiber from "effect/Fiber";
import * as Layer from "effect/Layer";
import * as Option from "effect/Option";
import * as Stream from "effect/Stream";
import * as TestClock from "effect/testing/TestClock";
import * as HttpClient from "effect/http/HttpClient";
import * as HttpClientRequest from "effect/http/HttpClientRequest";
import * as HttpClientResponse from "effect/http/HttpClientResponse";
import { vi } from "vite-plus/test";

import * as OpenCodeRuntime from "./OpenCodeRuntime.ts";
import { OpenCodeDriver } from "./driver.ts";
import { loadOpenCode2Catalog, loadOpenCode2DirectoryCatalog } from "./openCode2Catalog.ts";
import { OPENCODE_2_RESPONSES } from "./probeResponses.fixture.ts";
import { readSettledOpenCode2Catalog } from "./status.ts";
import * as OpenCode2Client from "./v2/OpenCode2Client.ts";
import * as OpenCode2ClientService from "./v2/OpenCode2ClientService.ts";
import { isServerUsageTimeout, readServerUsageLimits } from "./v2/usageLimits.ts";

const MODELS_BODY = `{"location":{"directory":"/project"},"data":[{"id":"step-5-preview-free","modelID":"step-5-preview-free","providerID":"opencode-go","name":"Step 5 Preview Free","compatibility":{"reasoningField":"reasoning_content"},"package":"@opencode/ai/providers/openai-compatible","settings":{"apiKey":"sk-demo-not-real","baseURL":"http://127.0.0.1:48990/v1","provider":"opencode-go"},"capabilities":{"tools":true,"input":["text","image","video"],"output":["text"]},"variants":[{"id":"low","settings":{"reasoningEffort":"low"}}],"time":{"released":1789516800000},"cost":[{"input":0,"output":0,"cache":{"read":0,"write":0}}],"status":"active","enabled":true,"limit":{"context":1000000,"input":1000000,"output":65536}}]}`;

const DEFAULT_MODEL_BODY = JSON.stringify({
  location: { directory: "/project" },
  data: JSON.parse(MODELS_BODY).data[0],
});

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

const noHttp = HttpClient.make(() => Effect.die("unexpected HTTP during lazy client warmup"));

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
  // Warm the lazy client module once so TestClock tests never race dynamic import transform.
  Layer.effectDiscard(
    OpenCode2ClientService.makeLazy.pipe(
      Effect.flatMap((client) =>
        client.connect({ baseUrl: "http://127.0.0.1:4096", password: "" }),
      ),
      Effect.provideService(HttpClient.HttpClient, noHttp),
    ),
  ),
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

  it.effect(
    "honors T3CODE_OPENCODE_PROBE_TIMEOUT_MS for slow /api/provider reads in loadOpenCode2Catalog and caps at 20s",
    () =>
      Effect.gen(function* () {
        const runCatalog = (
          providerReply: string | Effect.Effect<string>,
          environment: NodeJS.ProcessEnv,
        ) =>
          Effect.gen(function* () {
            const opencode = yield* OpenCode2Client.OpenCode2Client;
            const { client } = yield* opencode.connect({
              baseUrl: "http://127.0.0.1:4096",
              password: "secret",
            });
            return yield* loadOpenCode2Catalog(client, "/project", environment);
          }).pipe(
            Effect.provide(
              OpenCode2Client.layer.pipe(
                Layer.provide(
                  layerServerReplying({
                    "/api/model": MODELS_BODY,
                    "/api/provider": providerReply,
                  }),
                ),
              ),
            ),
            Effect.forkChild,
          );

        // Default 3s bound drops a 5s /api/provider read without failing models.
        const defaultStarted = yield* Deferred.make<void>();
        const defaultFiber = yield* runCatalog(
          Deferred.succeed(defaultStarted, undefined).pipe(
            Effect.andThen(Effect.as(Effect.sleep("5 seconds"), PROVIDERS_BODY)),
          ),
          {},
        );
        yield* Deferred.await(defaultStarted);
        yield* TestClock.adjust(Duration.millis(3_000 - 1));
        assert.isUndefined(defaultFiber.pollUnsafe());
        yield* TestClock.adjust(Duration.millis(1));
        const defaultModels = yield* Fiber.join(defaultFiber);
        assert.isUndefined(defaultModels[0]?.providerName);

        // Extended override waits for a 5s /api/provider read.
        const extendedStarted = yield* Deferred.make<void>();
        const extendedFiber = yield* runCatalog(
          Deferred.succeed(extendedStarted, undefined).pipe(
            Effect.andThen(Effect.as(Effect.sleep("5 seconds"), PROVIDERS_BODY)),
          ),
          { T3CODE_OPENCODE_PROBE_TIMEOUT_MS: "15000" },
        );
        yield* Deferred.await(extendedStarted);
        yield* TestClock.adjust("5 seconds");
        const extendedModels = yield* Fiber.join(extendedFiber);
        assert.strictEqual(extendedModels[0]?.providerName, "OpenCode Go");

        // Overrides above 20s are capped at 20s.
        const cappedStarted = yield* Deferred.make<void>();
        const cappedFiber = yield* runCatalog(
          Deferred.succeed(cappedStarted, undefined).pipe(Effect.andThen(Effect.never)),
          { T3CODE_OPENCODE_PROBE_TIMEOUT_MS: "60000" },
        );
        yield* Deferred.await(cappedStarted);
        yield* TestClock.adjust(Duration.millis(20_000 - 1));
        assert.isUndefined(cappedFiber.pollUnsafe());
        yield* TestClock.adjust(Duration.millis(1));
        const cappedModels = yield* Fiber.join(cappedFiber);
        assert.isUndefined(cappedModels[0]?.providerName);
      }),
  );

  it.effect.each([
    { name: "loadOpenCode2Catalog", load: loadOpenCode2Catalog },
    { name: "loadOpenCode2DirectoryCatalog", load: loadOpenCode2DirectoryCatalog },
  ])(
    "bounds /api/model/default against the settle budget, caps at 10s, and ignores host process.env when omitted ($name)",
    ({ load }) =>
      Effect.gen(function* () {
        const runCatalog = (
          defaultModelReply: string | Effect.Effect<string>,
          environment?: NodeJS.ProcessEnv,
        ) =>
          Effect.gen(function* () {
            const opencode = yield* OpenCode2Client.OpenCode2Client;
            const { client } = yield* opencode.connect({
              baseUrl: "http://127.0.0.1:4096",
              password: "secret",
            });
            return environment === undefined
              ? yield* load(client, "/project")
              : yield* load(client, "/project", environment);
          }).pipe(
            Effect.provide(
              OpenCode2Client.layer.pipe(
                Layer.provide(
                  layerServerReplying({
                    "/api/model": MODELS_BODY,
                    "/api/provider": PROVIDERS_BODY,
                    "/api/model/default": defaultModelReply,
                  }),
                ),
              ),
            ),
            Effect.forkChild,
          );

        const assertExactBound = (expectedMs: number, environment?: NodeJS.ProcessEnv) =>
          Effect.gen(function* () {
            const passStarted = yield* Deferred.make<void>();
            const passFiber = yield* runCatalog(
              Deferred.succeed(passStarted, undefined).pipe(
                Effect.andThen(
                  Effect.as(Effect.sleep(Duration.millis(expectedMs - 1)), DEFAULT_MODEL_BODY),
                ),
              ),
              environment,
            );
            yield* Deferred.await(passStarted);
            yield* TestClock.adjust(Duration.millis(expectedMs - 1));
            const passModels = yield* Fiber.join(passFiber);
            assert.strictEqual(passModels[0]?.isDefault, true);

            const timeoutStarted = yield* Deferred.make<void>();
            const timeoutFiber = yield* runCatalog(
              Deferred.succeed(timeoutStarted, undefined).pipe(
                Effect.andThen(
                  Effect.as(Effect.sleep(Duration.millis(expectedMs + 1)), DEFAULT_MODEL_BODY),
                ),
              ),
              environment,
            );
            yield* Deferred.await(timeoutStarted);
            yield* TestClock.adjust(Duration.millis(expectedMs - 1));
            assert.isUndefined(timeoutFiber.pollUnsafe());
            yield* TestClock.adjust(Duration.millis(1));
            const timeoutModels = yield* Fiber.join(timeoutFiber);
            assert.isUndefined(timeoutModels[0]?.isDefault);
          });

        // Empty env and <= 5s overrides stay at the exact 1000ms upstream default.
        yield* assertExactBound(1_000, {});
        yield* assertExactBound(1_000, { T3CODE_OPENCODE_PROBE_TIMEOUT_MS: "5000" });

        // 6000ms -> floor((6000 - 1000) / 2) = 2500ms (2 * 2500 + 250 = 5250 < 6000).
        yield* assertExactBound(2_500, { T3CODE_OPENCODE_PROBE_TIMEOUT_MS: "6000" });

        // 15000ms -> floor((15000 - 1000) / 2) = 7000ms (2 * 7000 + 250 = 14250 < 15000).
        yield* assertExactBound(7_000, { T3CODE_OPENCODE_PROBE_TIMEOUT_MS: "15000" });

        // 60000ms -> capped at 10000ms (2 * 10000 + 250 = 20250 < 60000).
        yield* assertExactBound(10_000, { T3CODE_OPENCODE_PROBE_TIMEOUT_MS: "60000" });

        // Omitting environment stays at 1000ms even when host process.env sets an override.
        yield* Effect.acquireUseRelease(
          Effect.sync(() => vi.stubEnv("T3CODE_OPENCODE_PROBE_TIMEOUT_MS", "15000")),
          () => assertExactBound(1_000),
          () => Effect.sync(() => vi.unstubAllEnvs()),
        );
      }),
  );

  it.effect(
    "settles a directory catalog inside the 15s settle budget when /api/model/default hangs",
    () =>
      Effect.gen(function* () {
        const env: NodeJS.ProcessEnv = { T3CODE_OPENCODE_PROBE_TIMEOUT_MS: "15000" };
        const firstDefaultStarted = yield* Deferred.make<void>();
        let defaultRequests = 0;
        const fiber = yield* Effect.gen(function* () {
          const opencode = yield* OpenCode2Client.OpenCode2Client;
          const { client } = yield* opencode.connect({
            baseUrl: "http://127.0.0.1:4096",
            password: "secret",
          });
          return yield* readSettledOpenCode2Catalog(
            loadOpenCode2DirectoryCatalog(client, "/project", env),
            env,
          );
        }).pipe(
          Effect.provide(
            OpenCode2Client.layer.pipe(
              Layer.provide(
                layerServerReplying({
                  "/api/model": MODELS_BODY,
                  "/api/provider": PROVIDERS_BODY,
                  "/api/model/default": Effect.suspend(() => {
                    defaultRequests += 1;
                    return Deferred.succeed(firstDefaultStarted, undefined).pipe(
                      Effect.andThen(Effect.never),
                    );
                  }),
                }),
              ),
            ),
          ),
          Effect.forkChild,
        );

        // Two 7000ms default-model timeouts + 250ms settle pause = 14250ms (< 15000ms budget).
        yield* Deferred.await(firstDefaultStarted);
        yield* TestClock.adjust(Duration.millis(7_000));
        yield* TestClock.adjust(Duration.millis(250));
        yield* TestClock.adjust(Duration.millis(7_000 - 1));
        assert.isUndefined(fiber.pollUnsafe());
        yield* TestClock.adjust(Duration.millis(1));
        const settled = yield* Fiber.join(fiber);
        assert.strictEqual(defaultRequests, 2);
        assert.strictEqual(Option.getOrThrow(settled).length, 1);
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
            { name: "T3CODE_OPENCODE_PROBE_TIMEOUT_MS", sensitive: false, value: "" },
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
          assert.isUndefined(workspaceUsage.get(snapshot!.usageLimits!));
        } else {
          assert.strictEqual(snapshot?.usageLimits?.needsUsageAccess, undefined);
          assert.strictEqual(snapshot?.usageLimits?.unavailable?.reason, "probeFailed");
          assert.strictEqual(snapshot?.usageLimits?.unavailable?.message, expectMessage);
          assert.strictEqual(goUsageReads, 0);
        }
      }).pipe(Effect.scoped, Effect.provide(TestClock.layer())),
    );

    it.effect.each([
      { label: "with usageAccess enabled", usageAccess: true },
      { label: "with usageAccess disabled", usageAccess: false },
    ] as const)(
      "preserves Zen-only workspaceUsage association and credentialFingerprint ($label)",
      ({ usageAccess }) =>
        Effect.gen(function* () {
          let goUsageReads = 0;
          const usageStarted = yield* Deferred.make<void>();
          const goWindow = { percent: 33, resetsAt: "2026-11-01T00:00:00.000Z" };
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
                Effect.as(
                  HttpClientResponse.fromWeb(
                    request,
                    Response.json({
                      location: { directory: "/work" },
                      data: {
                        workspace: {
                          id: "ws_zen",
                          name: "Zen Workspace",
                          usageURL: "https://opencode.ai/console",
                        },
                        budgets: [],
                      },
                    }),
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
            instanceId: ProviderInstanceId.make("opencode-zen-workspace"),
            usageAccess: Effect.succeed(usageAccess),
            displayName: undefined,
            environment: [
              {
                name: "OPENCODE_AUTH_CONTENT",
                sensitive: true,
                value: JSON.stringify({ "opencode-go": { type: "api", key: "test-go-key" } }),
              },
              { name: "OPENCODE_API_KEY", sensitive: true, value: "" },
              { name: "T3CODE_OPENCODE_PROBE_TIMEOUT_MS", sensitive: false, value: "" },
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
          yield* TestClock.adjust("5 seconds");
          const [snapshot] = Array.from(yield* Fiber.join(initial));
          const usageLimits = snapshot?.usageLimits;
          assert.isDefined(usageLimits);
          if (usageAccess) {
            assert.strictEqual(goUsageReads, 1);
            assert.strictEqual(usageLimits?.windows.length, 3);
            assert.strictEqual(
              workspaceUsage.get(usageLimits!)?.credentialFingerprint,
              "workspace:ws_zen",
            );
          } else {
            assert.strictEqual(goUsageReads, 0);
            assert.strictEqual(usageLimits?.needsUsageAccess, true);
            assert.strictEqual(usageLimits?.credentialFingerprint, "workspace:ws_zen");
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
              { name: "T3CODE_OPENCODE_PROBE_TIMEOUT_MS", sensitive: false, value: "" },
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
          yield* Deferred.await(usageStarted);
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

    it.effect.each([
      {
        name: "recovers Console workspace limits on the ~5m retry after initial cold-start Go fallback",
        recoveryMode: "workspace" as const,
      },
      {
        name: "stops ~5m workspace usage retries once Console responds authoritatively with no workspace",
        recoveryMode: "no-workspace" as const,
      },
    ])("$name", ({ recoveryMode }) =>
      Effect.gen(function* () {
        let goUsageReads = 0;
        let serverUsageCalls = 0;
        let modelReads = 0;
        let mode: "timeout" | "workspace" | "no-workspace" = "timeout";
        let usageStarted = yield* Deferred.make<void>();
        const goWindow = { percent: 25, resetsAt: "2026-11-01T00:00:00.000Z" };
        const workspaceMeter = {
          percent: 88,
          limited: false,
          resetsAt: Date.parse("2026-12-07T00:00:00Z"),
        };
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
          if (path === "/api/model") {
            modelReads += 1;
          }
          if (path === "/api/experimental/usage/limits") {
            serverUsageCalls += 1;
            return Deferred.succeed(usageStarted, undefined).pipe(
              Effect.andThen(
                mode === "timeout"
                  ? Effect.never
                  : Effect.succeed(
                      HttpClientResponse.fromWeb(
                        request,
                        Response.json(
                          mode === "workspace"
                            ? {
                                location: { directory: "/work" },
                                data: {
                                  workspace: {
                                    id: "ws_recovered",
                                    name: "Recovered Workspace",
                                    usageURL: "https://opencode.ai/console",
                                  },
                                  go: {
                                    rolling: workspaceMeter,
                                    weekly: workspaceMeter,
                                    monthly: workspaceMeter,
                                  },
                                  budgets: [],
                                },
                              }
                            : { location: { directory: "/work" }, data: null },
                        ),
                      ),
                    ),
              ),
            );
          }
          const body =
            path === "/api/info"
              ? JSON.parse(OPENCODE_2_RESPONSES["/api/info"].body)
              : path === "/api/model"
                ? JSON.parse(MODELS_BODY)
                : { location: { directory: "/work" }, data: [] };
          return Effect.succeed(HttpClientResponse.fromWeb(request, Response.json(body)));
        });
        const instance = yield* OpenCodeDriver.create({
          instanceId: ProviderInstanceId.make("opencode-usage-5m-retry"),
          usageAccess: Effect.succeed(true),
          displayName: undefined,
          environment: [
            {
              name: "OPENCODE_AUTH_CONTENT",
              sensitive: true,
              value: JSON.stringify({ "opencode-go": { type: "api", key: "test-go-key" } }),
            },
            { name: "OPENCODE_API_KEY", sensitive: true, value: "" },
            { name: "T3CODE_OPENCODE_PROBE_TIMEOUT_MS", sensitive: false, value: "" },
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
          Stream.filter((entry) => entry.status === "ready" && entry.usageLimits !== undefined),
          Stream.take(1),
          Stream.runCollect,
          Effect.forkChild,
        );
        yield* Deferred.await(usageStarted);
        yield* TestClock.adjust("6 seconds");
        const [initialSnapshot] = Array.from(yield* Fiber.join(initial));
        assert.strictEqual(initialSnapshot?.status, "ready");
        assert.strictEqual(initialSnapshot?.usageLimits?.unavailable, undefined);
        assert.strictEqual(initialSnapshot?.usageLimits?.windows[0]?.usedPercent, 25);
        assert.strictEqual(goUsageReads, 1);
        assert.strictEqual(serverUsageCalls, 1);
        const modelReadsAfterInit = modelReads;

        // Flip server to healthy recovery mode and advance 5 minutes (no manual refresh).
        usageStarted = yield* Deferred.make<void>();
        mode = recoveryMode;
        const nextUpdate = yield* instance.snapshot.streamChanges.pipe(
          Stream.filter(
            (entry) => entry.usageLimits?.checkedAt !== initialSnapshot?.usageLimits?.checkedAt,
          ),
          Stream.take(1),
          Stream.runCollect,
          Effect.forkChild,
        );
        yield* TestClock.adjust("5 minutes");
        yield* Deferred.await(usageStarted);
        const [recoveredSnapshot] = Array.from(yield* Fiber.join(nextUpdate));

        assert.strictEqual(serverUsageCalls, 2);
        assert.strictEqual(modelReads, modelReadsAfterInit);
        if (recoveryMode === "workspace") {
          assert.strictEqual(recoveredSnapshot?.usageLimits?.windows[0]?.usedPercent, 88);
          assert.strictEqual(
            recoveredSnapshot?.usageLimits?.credentialFingerprint,
            "workspace:ws_recovered",
          );
          assert.strictEqual(goUsageReads, 1);
        } else {
          assert.strictEqual(recoveredSnapshot?.usageLimits?.windows[0]?.usedPercent, 25);
          assert.strictEqual(goUsageReads, 2);
        }

        // Once Console responded authoritatively, no further periodic retries run.
        yield* TestClock.adjust("15 minutes");
        assert.strictEqual(serverUsageCalls, 2);
      }).pipe(Effect.scoped, Effect.provide(TestClock.layer())),
    );

    it.effect.each([
      {
        name: "keeps retrying after transient HTTP 500 failure following local Go fallback until workspace limits succeed",
        transientFailure: "http500" as const,
      },
      {
        name: "keeps retrying after transient connection error (Effect.catch) following local Go fallback until workspace limits succeed",
        transientFailure: "connectionError" as const,
      },
    ])("$name", ({ transientFailure }) =>
      Effect.gen(function* () {
        let goUsageReads = 0;
        let serverUsageCalls = 0;
        let serverRunning = true;
        let failNextStart = false;
        let mode: "timeout" | "http500" | "workspace" = "timeout";
        let usageStarted = yield* Deferred.make<void>();
        let failedStartAttempted = yield* Deferred.make<void>();
        const goWindow = { percent: 25, resetsAt: "2026-11-01T00:00:00.000Z" };
        const workspaceMeter = {
          percent: 88,
          limited: false,
          resetsAt: Date.parse("2026-12-07T00:00:00Z"),
        };
        const runtime = {
          runOpenCodeCommand: () =>
            Effect.succeed({ stdout: "opencode v2.0.18\n", stderr: "", code: 0 }),
          startOpenCodeServerProcess: ({
            verify,
          }: Parameters<
            OpenCodeRuntime.OpenCodeRuntime["Service"]["startOpenCodeServerProcess"]
          >[0]) =>
            Effect.gen(function* () {
              if (failNextStart) {
                yield* Deferred.succeed(failedStartAttempted, undefined);
                return yield* new OpenCodeRuntime.OpenCodeRuntimeError({
                  operation: "startOpenCodeServerProcess",
                  detail: "transient server restart failure",
                });
              }
              const url = "http://127.0.0.1:4096";
              const version = verify ? yield* verify(url) : "2.0.18";
              return {
                url,
                version,
                isRunning: Effect.sync(() => serverRunning),
                exitCode: Effect.never,
              };
            }),
          connectToOpenCodeServer: () => Effect.die("unexpected 1.x connect"),
        } as unknown as OpenCodeRuntime.OpenCodeRuntime["Service"];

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
            serverUsageCalls += 1;
            if (mode === "timeout") {
              return Deferred.succeed(usageStarted, undefined).pipe(Effect.andThen(Effect.never));
            }
            if (mode === "http500") {
              return Deferred.succeed(usageStarted, undefined).pipe(
                Effect.as(
                  HttpClientResponse.fromWeb(
                    request,
                    Response.json({ message: "Upstream Console unavailable." }, { status: 500 }),
                  ),
                ),
              );
            }
            return Deferred.succeed(usageStarted, undefined).pipe(
              Effect.as(
                HttpClientResponse.fromWeb(
                  request,
                  Response.json({
                    location: { directory: "/work" },
                    data: {
                      workspace: {
                        id: "ws_recovered_after_500",
                        name: "Recovered Workspace",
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
                ),
              ),
            );
          }
          const body =
            path === "/api/info"
              ? JSON.parse(OPENCODE_2_RESPONSES["/api/info"].body)
              : path === "/api/model"
                ? JSON.parse(MODELS_BODY)
                : { location: { directory: "/work" }, data: [] };
          return Effect.succeed(HttpClientResponse.fromWeb(request, Response.json(body)));
        });

        const instance = yield* OpenCodeDriver.create({
          instanceId: ProviderInstanceId.make(`opencode-usage-retry-${transientFailure}`),
          usageAccess: Effect.succeed(true),
          displayName: undefined,
          environment: [
            {
              name: "OPENCODE_AUTH_CONTENT",
              sensitive: true,
              value: JSON.stringify({ "opencode-go": { type: "api", key: "test-go-key" } }),
            },
            { name: "OPENCODE_API_KEY", sensitive: true, value: "" },
            { name: "T3CODE_OPENCODE_PROBE_TIMEOUT_MS", sensitive: false, value: "" },
          ],
          enabled: true,
          config: OpenCodeDriver.defaultConfig(),
        }).pipe(
          Effect.provide(
            TestProviderHost.layer({
              settings: { ...DEFAULT_SERVER_SETTINGS, enableProviderUpdateChecks: false },
            }),
          ),
          Effect.provideService(OpenCodeRuntime.OpenCodeRuntime, runtime),
          Effect.provideService(HttpClient.HttpClient, server),
        );

        // 1. Cold-start timeout falls back to healthy local Go usage limits.
        const initial = yield* instance.snapshot.streamChanges.pipe(
          Stream.filter((entry) => entry.status === "ready" && entry.usageLimits !== undefined),
          Stream.take(1),
          Stream.runCollect,
          Effect.forkChild,
        );
        yield* Deferred.await(usageStarted);
        yield* TestClock.adjust("6 seconds");
        const [initialSnapshot] = Array.from(yield* Fiber.join(initial));
        assert.strictEqual(initialSnapshot?.status, "ready");
        assert.strictEqual(initialSnapshot?.usageLimits?.unavailable, undefined);
        assert.strictEqual(initialSnapshot?.usageLimits?.windows[0]?.usedPercent, 25);
        assert.strictEqual(goUsageReads, 1);
        assert.strictEqual(serverUsageCalls, 1);

        // 2. First ~5m retry hits transient failure (HTTP 500 or Effect.catch connection error):
        //    healthy Go fallback is retained, AND retry loop remains active.
        usageStarted = yield* Deferred.make<void>();
        failedStartAttempted = yield* Deferred.make<void>();
        if (transientFailure === "http500") {
          mode = "http500";
        } else {
          serverRunning = false;
          failNextStart = true;
        }
        yield* TestClock.adjust("5 minutes");
        if (transientFailure === "http500") {
          yield* Deferred.await(usageStarted);
          assert.strictEqual(serverUsageCalls, 2);
        } else {
          yield* Deferred.await(failedStartAttempted);
          assert.strictEqual(serverUsageCalls, 1);
        }
        const afterTransient = yield* instance.snapshot.getSnapshot;
        assert.strictEqual(afterTransient.usageLimits?.unavailable, undefined);
        assert.strictEqual(afterTransient.usageLimits?.windows[0]?.usedPercent, 25);
        assert.strictEqual(goUsageReads, 1);

        // 3. Subsequent ~5m retry recovers Console workspace limits cleanly without manual refresh.
        usageStarted = yield* Deferred.make<void>();
        serverRunning = true;
        failNextStart = false;
        mode = "workspace";
        const recovered = yield* instance.snapshot.streamChanges.pipe(
          Stream.filter(
            (entry) =>
              entry.usageLimits?.credentialFingerprint === "workspace:ws_recovered_after_500",
          ),
          Stream.take(1),
          Stream.runCollect,
          Effect.forkChild,
        );
        yield* TestClock.adjust("5 minutes");
        yield* Deferred.await(usageStarted);
        const [recoveredSnapshot] = Array.from(yield* Fiber.join(recovered));
        assert.strictEqual(recoveredSnapshot?.usageLimits?.unavailable, undefined);
        assert.strictEqual(recoveredSnapshot?.usageLimits?.windows[0]?.usedPercent, 88);
        assert.strictEqual(
          recoveredSnapshot?.usageLimits?.credentialFingerprint,
          "workspace:ws_recovered_after_500",
        );
        assert.strictEqual(goUsageReads, 1);
        const expectedCallsAfterRecovery = transientFailure === "http500" ? 3 : 2;
        assert.strictEqual(serverUsageCalls, expectedCallsAfterRecovery);

        // 4. Once Console responded authoritatively with workspace limits, no further retries run.
        yield* TestClock.adjust("15 minutes");
        assert.strictEqual(serverUsageCalls, expectedCallsAfterRecovery);
      }).pipe(Effect.scoped, Effect.provide(TestClock.layer())),
    );
  });
});
