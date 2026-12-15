import type { OpenCodeClient } from "@opencode/client/effect";
import { resolveProviderProbeTimeoutMs } from "@t3tools/provider-core/server/snapshotProbe";
import * as Effect from "effect/Effect";

import * as OpenCodeRuntime from "./OpenCodeRuntime.ts";
import { openCodePrice, type OpenCode2Model } from "./status.ts";

// Cold catalogs take seconds; model reads already retry empty catalogs.
const PROVIDER_NAME_TIMEOUT_MS = 3_000;
const PROVIDER_NAME_MAX_TIMEOUT_MS = 20_000;

const locationOf = (directory: string | undefined) =>
  directory === undefined ? {} : { location: { directory } };

const listProviders = (
  client: OpenCodeClient,
  directory: string | undefined,
  environment?: NodeJS.ProcessEnv,
) =>
  client.provider.list(locationOf(directory)).pipe(
    Effect.timeout(
      Math.min(
        PROVIDER_NAME_MAX_TIMEOUT_MS,
        resolveProviderProbeTimeoutMs("opencode", PROVIDER_NAME_TIMEOUT_MS, environment),
      ),
    ),
    Effect.map((list) => list.data),
  );

const readCatalog = <E>(
  client: OpenCodeClient,
  directory: string | undefined,
  providers: Effect.Effect<ReadonlyArray<{ readonly id: string; readonly name: string }>, E>,
): Effect.Effect<ReadonlyArray<OpenCode2Model>, OpenCodeRuntime.OpenCodeRuntimeError> =>
  Effect.all(
    {
      // Callers bound the read: a busy host can hold it past OpenCode's own activation wait.
      models: client.model.list(locationOf(directory)).pipe(Effect.map((list) => list.data)),
      providers,
    },
    { concurrency: "unbounded" },
  ).pipe(
    Effect.map(({ models, providers }) => {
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
  environment?: NodeJS.ProcessEnv,
) =>
  readCatalog(
    client,
    directory,
    listProviders(client, directory, environment).pipe(Effect.orElseSucceed(() => [])),
  );

/** Missing provider names would relabel every model, so a read nothing settles needs them. */
export const loadOpenCode2DirectoryCatalog = Effect.fn(
  "OpenCodeRuntime.loadOpenCode2DirectoryCatalog",
)((client: OpenCodeClient, directory: string | undefined, environment?: NodeJS.ProcessEnv) =>
  readCatalog(client, directory, listProviders(client, directory, environment)),
);
