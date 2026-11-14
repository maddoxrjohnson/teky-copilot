import { defineConfig, devices } from "@playwright/test";

import { DATA_DIR } from "./e2e/data-dir";

// Ports of their own, so the suite can run next to a dev stack on 3000 and 8000.
const API_PORT = 8100;
const WEB_PORT = 3100;
const API_URL = `http://localhost:${API_PORT}`;
const WEB_URL = `http://localhost:${WEB_PORT}`;

/**
 * Smoke tests against the real stack: the API on a freshly seeded demo database and a
 * production build of the dashboard. Needs Postgres and Redis on their usual local ports.
 */
export default defineConfig({
  testDir: "e2e",
  // The tests share one seeded database and some of them change it.
  fullyParallel: false,
  workers: 1,
  forbidOnly: !!process.env.CI,
  // A retry would rerun the serial suite on a database its first attempt already changed.
  retries: 0,
  reporter: process.env.CI ? [["github"], ["html", { open: "never" }]] : "list",
  use: {
    baseURL: WEB_URL,
    trace: "retain-on-failure",
  },
  projects: [{ name: "chromium", use: { ...devices["Desktop Chrome"] } }],
  webServer: [
    {
      command: "../scripts/e2e-api.sh",
      url: `${API_URL}/health`,
      env: {
        E2E_API_PORT: String(API_PORT),
        TEKY_ENV: "test",
        TEKY_DATABASE_URL:
          process.env.E2E_DATABASE_URL ?? "postgresql+asyncpg://teky:teky@localhost:5432/teky_e2e",
        TEKY_REDIS_URL: process.env.E2E_REDIS_URL ?? "redis://localhost:6379/15",
        TEKY_WEB_ORIGIN: WEB_URL,
        // A throwaway copy of the example files, which the onboarding spec deletes and restores.
        E2E_DATA_DIR: DATA_DIR,
        TEKY_RESUME_PATH: `${DATA_DIR}/resume/master.yaml`,
        TEKY_PREFERENCES_PATH: `${DATA_DIR}/preferences.yaml`,
        TEKY_PROFILE_PATH: `${DATA_DIR}/profile.yaml`,
        // Overrides any key in the repo's .env, so the suite never calls the real model.
        TEKY_ANTHROPIC_API_KEY: "",
        TEKY_ARTIFACTS_DIR: "var/e2e",
      },
      // Every run needs the database it seeds, so never attach to a server already running.
      reuseExistingServer: false,
      stdout: "pipe",
      timeout: 180_000,
    },
    {
      // The standalone server is what the image runs; it needs the static assets beside it.
      command:
        "pnpm build && cp -r public .next/e2e/standalone/ && cp -r .next/e2e/static .next/e2e/standalone/.next/e2e/ && node .next/e2e/standalone/server.js",
      url: WEB_URL,
      env: {
        NEXT_DIST_DIR: ".next/e2e",
        NEXT_PUBLIC_API_URL: API_URL,
        PORT: String(WEB_PORT),
        HOSTNAME: "localhost",
      },
      reuseExistingServer: false,
      timeout: 300_000,
    },
  ],
});
