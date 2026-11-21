import fs from "node:fs";
import path from "node:path";

import { expect, test } from "@playwright/test";

import { DATA_DIR } from "./data-dir";

const API_URL = "http://localhost:8100";
// Taken away so the API reads as a new install; the master resume stays.
const MISSING = ["profile.yaml", "preferences.yaml"];

test.describe.configure({ mode: "serial" });

test.beforeAll(() => {
  for (const name of MISSING) fs.rmSync(path.join(DATA_DIR, name), { force: true });
});

// The smoke spec runs next, on the example files.
test.afterAll(() => {
  for (const name of MISSING) {
    const example = name.replace(".yaml", ".example.yaml");
    fs.copyFileSync(path.join(DATA_DIR, example), path.join(DATA_DIR, name));
  }
});

function question(page: import("@playwright/test").Page, legend: string, answer: "Yes" | "No") {
  return page.getByRole("group", { name: legend }).getByRole("radio", { name: answer }).check();
}

test("a new install is walked through setup, then left alone", async ({
  page,
  request,
  browser,
}) => {
  await page.goto("/review");
  await expect(page).toHaveURL(/\/onboarding$/);
  const heading = page.getByRole("heading", { name: /^Step \d of 8/ });
  await expect(heading).toHaveText("Step 4 of 8: A few questions");

  await page.getByLabel("Legal first name").fill("Riley");
  await page.getByLabel("Legal last name").fill("Example");
  await page.getByLabel("Email").fill("riley@example.com");
  await page.getByLabel("Phone").fill("555-0100");
  await page.getByLabel("City").fill("Springfield");
  await page.getByLabel("State").fill("IL");
  await question(page, "Are you allowed to work in the US?", "Yes");
  await question(page, "Do you need visa sponsorship to work in the US now?", "No");
  await question(page, "Will you need visa sponsorship in the future?", "No");
  await question(page, "Are you willing to relocate?", "No");
  await page.getByRole("button", { name: "Next" }).click();

  await expect(heading).toHaveText("Step 5 of 8: What you’re looking for");
  await page.getByLabel("Job titles").fill("Business Analyst");
  await page.getByLabel("Locations").fill("Chicago, IL");
  await page.getByRole("button", { name: "Next" }).click();

  await expect(heading).toHaveText("Step 6 of 8: Gmail");
  await page.getByRole("button", { name: "Skip for now" }).click();

  await expect(heading).toHaveText("Step 7 of 8: Browser extension");
  await page.getByRole("button", { name: "Pair the extension" }).click();
  await expect(page.getByLabel("Connection code", { exact: true })).not.toHaveValue("");
  await expect(page.getByText("Paired", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Next" }).click();

  await expect(heading).toHaveText("Step 8 of 8: Done");
  const checklist = page.getByRole("list", { name: "Setup checklist" });
  await expect(checklist).toContainText("Your answers");
  await expect(checklist.getByRole("button", { name: "Gmail" })).toBeVisible();

  const saved = await request.get(`${API_URL}/api/preferences`);
  expect(saved.ok()).toBe(true);
  expect((await saved.json()).resume_mode).toBe("as_is");

  await page.getByRole("link", { name: "Go to your review queue" }).click();
  await expect(page).toHaveURL(/\/review$/);

  // A fresh tab has no record of an earlier redirect, so only the saved setup keeps it here.
  const fresh = await browser.newContext({ baseURL: test.info().project.use.baseURL });
  try {
    const tab = await fresh.newPage();
    const checked = tab.waitForResponse((resp) => resp.url().endsWith("/api/onboarding"));
    await tab.goto("/review");
    expect((await (await checked).json()).preferences).toBe(true);
    // Room for a redirect to happen once the check has loaded.
    await tab.waitForTimeout(500);
    await expect(tab).toHaveURL(/\/review$/);
    await expect(tab.getByRole("heading", { name: "Applications" })).toBeVisible();
  } finally {
    await fresh.close();
  }
});
