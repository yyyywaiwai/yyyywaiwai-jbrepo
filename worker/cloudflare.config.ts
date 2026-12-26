import { bindings, defineConfig, triggers } from "cf/config";

export default defineConfig({
  worker: {
    name: "jbrepo-downloads",
    entrypoint: "./index.js",
    compatibilityDate: "2026-12-26",
    workersDev: false,
    previewUrls: false,
    env: { DB: bindings.d1({ name: "jbrepo-downloads" }) },
    triggers: [triggers.fetch({ pattern: "repo.yyyywaiwai.com/debs/*", zone: "yyyywaiwai.com" })],
    observability: {
      enabled: true,
      logs: { invocationLogs: false },
      traces: { enabled: true, headSamplingRate: 0.01 },
    },
  },
});
