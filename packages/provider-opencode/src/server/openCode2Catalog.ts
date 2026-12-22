import type { OpenCodeClient } from "@opencode/client/effect";
import { resolveProviderProbeTimeoutMs } from "@t3tools/provider-core/server/snapshotProbe";
import * as Effect from "effect/Effect";

import * as OpenCodeRuntime from "./OpenCodeRuntime.ts";
import { openCodePrice, type OpenCode2Model } from "./status.ts";

// Cold catalogs take seconds; model reads already retry empty catalogs.
const PROVIDER_NAME_TIMEOUT_MS = 3_000;
const PROVIDER_NAME_MAX_TIMEOUT_MS = 20_000;
// A settled catalog needs two reads (plus a 250ms pause) inside the settle budget, so the default
// stays at 1s and probe overrides stay strictly below half the settle budget, capped at 10s.
const DEFAULT_MODEL_SETTLE_BUDGET_MS = 5_000;
const DEFAULT_MODEL_TIMEOUT_MS = 1_000;
const DEFAULT_MODEL_MAX_TIMEOUT_MS = 10_000;

const resolveDefaultModelTimeoutMs = (environment: NodeJS.ProcessEnv = {}): number => {
  const settleBudgetMs = resolveProviderProbeTimeoutMs(
    "opencode",
    DEFAULT_MODEL_SETTLE_BUDGET_MS,
    environment,
  );
  if (settleBudgetMs <= DEFAULT_MODEL_SETTLE_BUDGET_MS) {
    return DEFAULT_MODEL_TIMEOUT_MS;
  }
  return Math.min(
    DEFAULT_MODEL_MAX_TIMEOUT_MS,
    Math.floor((settleBudgetMs - DEFAULT_MODEL_TIMEOUT_MS) / 2),
  );
};

const locationOf = (directory: string | undefined) =>
  directory === undefined ? {} : { location: { directory } };

const listProviders = (client: OpenCodeClient, directory: string | undefined) =>
  client.provider.list(locationOf(directory)).pipe(Effect.map((list) => list.data));

/** OpenCode's own pick (configured default, else its fallback); optional, so it cannot stall models. */
const readDefaultModel = (
  client: OpenCodeClient,
  directory: string | undefined,
  environment: NodeJS.ProcessEnv = {},
) =>
  client.model.default(locationOf(directory)).pipe(
    Effect.map((result) => result.data),
    Effect.timeout(resolveDefaultModelTimeoutMs(environment)),
    Effect.orElseSucceed(() => undefined),
  );

const readCatalog = <E>(
  client: OpenCodeClient,
  directory: string | undefined,
  providers: Effect.Effect<ReadonlyArray<{ readonly id: string; readonly name: string }>, E>,
  environment: NodeJS.ProcessEnv = {},
): Effect.Effect<ReadonlyArray<OpenCode2Model>, OpenCodeRuntime.OpenCodeRuntimeError> =>
  Effect.all(
    {
      // Callers bound the read: a busy host can hold it past OpenCode's own activation wait.
      models: client.model.list(locationOf(directory)).pipe(Effect.map((list) => list.data)),
      providers,
      defaultModel: readDefaultModel(client, directory, environment),
    },
    { concurrency: "unbounded" },
  ).pipe(
    Effect.map(({ models, providers, defaultModel }) => {
      const providerNames = new Map(providers.map((provider) => [provider.id, provider.name]));
      return models.map((model) => {
        const providerName = providerNames.get(model.providerID);
        const baseCost = model.cost.find((cost) => cost.tier === undefined);
        return {
          providerID: model.providerID,
          id: model.id,
          name: model.name,
          ...(providerName ? { providerName } : {}),
          variants: model.variants.map((variant) => ({ id: variant.id })),
          family: model.family,
          released: model.time.released,
          deprecated: model.status === "deprecated",
          ...(baseCost ? { price: openCodePrice(baseCost) } : {}),
          ...(model.providerID === defaultModel?.providerID && model.id === defaultModel.id
            ? { isDefault: true }
            : {}),
        };
      });
    }),
    Effect.mapError(
      (cause) =>
        new OpenCodeRuntime.OpenCodeRuntimeError({
          operation: "model.list",
          detail: "The OpenCode server could not list its models.",
          cause,
        }),
    ),
  );

/** Provider names are optional decoration; bound their read so models cannot stall. */
export const loadOpenCode2Catalog = (
  client: OpenCodeClient,
  directory: string | undefined,
  environment: NodeJS.ProcessEnv = {},
) =>
  readCatalog(
    client,
    directory,
    listProviders(client, directory).pipe(
      Effect.timeout(
        Math.min(
          PROVIDER_NAME_MAX_TIMEOUT_MS,
          resolveProviderProbeTimeoutMs("opencode", PROVIDER_NAME_TIMEOUT_MS, environment),
        ),
      ),
      Effect.orElseSucceed(() => []),
    ),
    environment,
  );

/**
 * Missing provider names would relabel every model, so a read nothing settles needs them. A cold
 * location can take longer than the name timeout, so they share the caller's bound with the models.
 */
export const loadOpenCode2DirectoryCatalog = Effect.fn(
  "OpenCodeRuntime.loadOpenCode2DirectoryCatalog",
)((client: OpenCodeClient, directory: string | undefined, environment: NodeJS.ProcessEnv = {}) =>
  readCatalog(client, directory, listProviders(client, directory), environment),
);
