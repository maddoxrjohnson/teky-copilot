import { defineConfig } from "@playwright/test";

// Ports of their own, so the suite can run beside a dev stack and the dashboard's e2e suite.
export const API_URL = "http://localhost:8200";
export const PAGES_URL = "http://localhost:8301";

/**
 * Loads the built extension into Chromium and drives its popup against synthetic board pages
 * served from localhost, with the real API on a freshly seeded demo database. Needs Postgres
 * and Redis on their usual local ports, and `pnpm build` first.
 */
export default defineConfig({
  testDir: "e2e",
  fullyParallel: false,
  workers: 1,
  forbidOnly: !!process.env.CI,
  retries: 0,
  reporter: process.env.CI ? [["github"], ["html", { open: "never" }]] : "list",
  use: { trace: "retain-on-failure" },
  webServer: [
    {
      command: "../scripts/e2e-api.sh",
      url: `${API_URL}/health`,
      env: {
        E2E_API_PORT: "8200",
        TEKY_ENV: "test",
        TEKY_DATABASE_URL:
          process.env.E2E_DATABASE_URL ??
          "postgresql+asyncpg://teky:teky@localhost:5432/teky_extension_e2e",
        TEKY_REDIS_URL: process.env.E2E_REDIS_URL ?? "redis://localhost:6379/14",
        TEKY_RESUME_PATH: "resume/example.yaml",
        TEKY_PREFERENCES_PATH: "preferences.example.yaml",
        TEKY_PROFILE_PATH: "profile.example.yaml",
        // Overrides any key in the repo's .env, so the suite never calls the real model.
        TEKY_ANTHROPIC_API_KEY: "",
        TEKY_ARTIFACTS_DIR: "var/extension-e2e",
        // No LLM in the suite: every call fails fast, so the copilot answers from the profile
        // and flags the rest, as it does when the API is down.
        ANTHROPIC_API_KEY: "e2e-no-llm",
        ANTHROPIC_BASE_URL: "http://127.0.0.1:9",
        TEKY_LLM_MAX_RETRIES: "0",
      },
      reuseExistingServer: false,
      stdout: "pipe",
      timeout: 180_000,
    },
    {
      command: "node e2e/serve.mjs",
      url: `${PAGES_URL}/handshake-apply.html`,
      env: { PAGES_PORT: "8301" },
      reuseExistingServer: false,
    },
  ],
});
