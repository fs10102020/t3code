import { createRequire } from "node:module";
import path from "node:path";

const cwd = process.cwd();
const require = createRequire(path.join(cwd, "package.json"));
const { defaultInclude, defineConfig } = require("vite-plus");

export default defineConfig({
  test: {
    testTimeout: 15_000,
    globalSetup: [],
    include: [...defaultInclude, "../../native/kde-snap-shot/src/*.test.ts"],
    exclude: ["**/node_modules/**", "src/preview/PickPreload.test.ts"],
    setupFiles: [
      path.resolve(cwd, "../../packages/shared/src/testing/longTempDir.ts"),
      path.resolve(cwd, "../../packages/shared/src/testing/providerEnv.ts"),
      path.resolve(cwd, "../../packages/shared/src/testing/gitEnv.ts"),
    ],
  },
});
