import { cpSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";

import {
  chromium,
  expect,
  test as base,
  type APIRequestContext,
  type BrowserContext,
  type Page,
} from "@playwright/test";

import { API_URL, PAGES_URL } from "../playwright.config";
import { idFromKey } from "../test/extension-id";

// What `teky seed-demo` puts in the database; see backend/src/teky/services/demo.py.
const COPILOT_JOB = "Junior Python Developer";
const COPILOT_COMPANY = "Copperleaf Health";
const LINKEDIN_CONTACT = "Marcus Bell";
// Known only from an alert, so it waits for a description.
const WAITING_JOB = "Software Engineer, New Grad";
const WAITING_COMPANY = "Fernhollow Robotics";

const DIST = resolve(import.meta.dirname, "../dist");
// The manifest's key fixes the ID, so the copy in a temp folder has the same one as any install.
const manifestKey = (
  JSON.parse(readFileSync(join(DIST, "manifest.json"), "utf8")) as { key?: string }
).key;
if (!manifestKey) throw new Error("dist/manifest.json has no key: run `pnpm build` first");

// The real extension reaches a tab through activeTab, granted when the user clicks its toolbar
// button. Playwright can't click that button, so the copy under test gets the same access to the
// synthetic pages' origin, and nothing else, ahead of time.
function extensionUnderTest(): string {
  const dir = mkdtempSync(join(tmpdir(), "teky-copilot-ext-"));
  cpSync(DIST, dir, { recursive: true });
  const path = join(dir, "manifest.json");
  const manifest = JSON.parse(readFileSync(path, "utf8")) as Record<string, unknown>;
  writeFileSync(path, JSON.stringify({ ...manifest, host_permissions: [`${PAGES_URL}/*`] }));
  return dir;
}

const test = base.extend<
  { pages: { popup: (tab: Page) => Promise<Page>; open: (path: string) => Promise<Page> } },
  { chrome: BrowserContext; extension: string; token: string }
>({
  extension: [
    // eslint-disable-next-line no-empty-pattern
    async ({}, use) => {
      const dir = extensionUnderTest();
      await use(dir);
      rmSync(dir, { recursive: true, force: true });
    },
    { scope: "worker" },
  ],
  chrome: [
    async ({ extension }, use) => {
      const profile = mkdtempSync(join(tmpdir(), "teky-copilot-"));
      const context = await chromium.launchPersistentContext(profile, {
        channel: "chromium",
        args: [`--disable-extensions-except=${extension}`, `--load-extension=${extension}`],
      });
      await use(context);
      await context.close();
      rmSync(profile, { recursive: true, force: true });
    },
    { scope: "worker" },
  ],
  token: [
    async ({ playwright }, use) => {
      const dashboard = await playwright.request.newContext({ baseURL: API_URL });
      const created = await dashboard.post("/api/copilot/pairings", {
        data: { label: "e2e" },
      });
      expect(created.status()).toBe(201);
      await use(((await created.json()) as { token: string }).token);
      await dashboard.dispose();
    },
    { scope: "worker" },
  ],
  pages: async ({ chrome: context }, use) => {
    // Closed after each test, so a later popup's active-tab lookup only sees that test's tabs.
    const opened: Page[] = [];
    await use({
      open: async (path) => {
        const page = await context.newPage();
        opened.push(page);
        await page.goto(`${PAGES_URL}/${path}`);
        return page;
      },
      // The popup works on the active tab, so the board page has to be in front when it opens.
      popup: async (tab) => {
        const popup = await context.newPage();
        opened.push(popup);
        await tab.bringToFront();
        await popup.goto(`chrome-extension://${idFromKey(manifestKey)}/popup.html`);
        return popup;
      },
    });
    await Promise.all(opened.map((page) => page.close()));
  },
});

test.describe.configure({ mode: "serial" });

async function connect(popup: Page, token: string) {
  for (const id of ["#settings", "#advanced"]) {
    const details = popup.locator(id);
    if (!(await details.evaluate((el: HTMLDetailsElement) => el.open))) {
      await details.locator(":scope > summary").click();
    }
  }
  await popup.getByLabel("API base URL").fill(API_URL);
  await popup.getByLabel("Pairing token").fill(token);
  await popup.getByRole("button", { name: "Save" }).click();
  await expect(popup.locator("#status")).toHaveText("Connected");
}

async function recorded(page: Page) {
  return page.evaluate(
    () => (window as unknown as { recorded: { submits: number; clicks: string[] } }).recorded,
  );
}

function only<T>(items: T[]): T {
  expect(items).toHaveLength(1);
  return items[0] as T;
}

async function api<T>(request: APIRequestContext, path: string): Promise<T> {
  const response = await request.get(`${API_URL}${path}`);
  expect(response.ok()).toBe(true);
  return (await response.json()) as T;
}

test("an unpaired popup asks for a token", async ({ pages }) => {
  const tab = await pages.open("handshake-apply.html");
  const popup = await pages.popup(tab);

  await expect(popup.locator("#status")).toHaveText("Not connected");
  await expect(popup.getByRole("button", { name: "Fill this form" })).toBeDisabled();
  const code = Buffer.from(JSON.stringify({ v: 1, url: API_URL, token: "whatever" })).toString(
    "base64url",
  );
  await popup.getByLabel("Connection code").fill(code);
  await popup.getByRole("button", { name: "Connect" }).click();
  await expect(popup.locator("#message")).toContainText("rejected the pairing token");

  await popup.locator("#advanced > summary").click();
  await popup.getByLabel("API base URL").fill("http://teky.example.com");
  await popup.getByLabel("Pairing token").fill("whatever");
  await popup.getByRole("button", { name: "Save" }).click();
  await expect(popup.locator("#message")).toContainText("https://");

  await popup.getByLabel("API base URL").fill(API_URL);
  await popup.getByRole("button", { name: "Save" }).click();
  await expect(popup.locator("#message")).toContainText("rejected the pairing token");
  await expect(popup.locator("#status")).toHaveText("Not connected");
});

test("fills the open application from the approved packet and leaves submitting to the user", async ({
  pages,
  token,
  request,
}) => {
  const tab = await pages.open("handshake-apply.html");
  const popup = await pages.popup(tab);
  await connect(popup, token);
  await expect(popup.getByLabel("Queued application")).toContainText(
    `${COPILOT_JOB} — ${COPILOT_COMPANY}`,
  );

  // The page told the popup which application it is by its title and company alone, which is
  // never sure enough to fill without asking.
  const asked = new Promise<string>((done) =>
    popup.once("dialog", (dialog) => {
      done(dialog.message());
      void dialog.accept();
    }),
  );
  await popup.getByRole("button", { name: "Fill this form" }).click();
  expect(await asked).toBe(`Fill this form as ${COPILOT_JOB} — ${COPILOT_COMPANY}?`);
  // The first read only saves Teky's answers for the user to approve on the Form tab.
  await expect(popup.locator("#message")).toContainText("Approve them there");
  expect(await recorded(tab)).toEqual({ submits: 0, clicks: [] });
  await expect(tab.getByLabel("First name")).toHaveValue("");

  const pending = await api<{ items: { id: string; subject: { job_title: string } }[] }>(
    request,
    "/api/review-items?kind=application&status=pending",
  );
  const review = only(pending.items.filter((item) => item.subject.job_title === COPILOT_JOB));
  expect(
    (await request.post(`${API_URL}/api/review-items/${review.id}/approve`, { data: {} })).ok(),
  ).toBe(true);

  // The popup remembers which application it picked, so the second Fill doesn't ask again.
  await popup.getByRole("button", { name: "Fill this form" }).click();
  await expect(popup.locator("#message")).toContainText(/Filled \d+, \d+ to check/);
  await expect(popup.locator("#match")).toContainText(`${COPILOT_JOB} — ${COPILOT_COMPANY}`);

  await expect(tab.getByLabel("First name")).toHaveValue("Jordan");
  await expect(tab.getByLabel("Last name")).toHaveValue("Rivera");
  await expect(tab.getByLabel("Email")).toHaveValue("jordan.rivera@example.com");
  await expect(tab.getByLabel("Phone")).toHaveValue("(555) 014-2290");
  await expect(tab.getByLabel("LinkedIn profile")).toHaveValue(
    "https://www.linkedin.com/in/jordan-rivera-example",
  );
  await expect(tab.getByLabel(/require visa sponsorship/)).toHaveValue("n");

  const resume = await tab.locator("input[type=file]").evaluate((input: HTMLInputElement) => {
    const file = input.files?.[0];
    return file && { name: file.name, type: file.type, size: file.size };
  });
  expect(resume).toMatchObject({ type: "application/pdf" });
  expect(resume?.size).toBeGreaterThan(0);

  // Blue for what Teky filled, red for the essay nobody could answer without an LLM.
  await expect(tab.getByLabel("Email")).toHaveCSS("outline-color", "rgb(37, 99, 235)");
  await expect(tab.getByLabel(/Why do you want/)).toHaveCSS("outline-color", "rgb(220, 38, 38)");
  await expect(tab.getByLabel(/Why do you want/)).toHaveValue("");
  // The badges sit in a closed shadow root, out of reach of the page's own scripts.
  await expect(tab.locator("teky-copilot")).toBeAttached();
  expect(await tab.locator("teky-copilot").evaluate((host) => host.shadowRoot)).toBeNull();

  expect(await recorded(tab)).toEqual({ submits: 0, clicks: [] });
  await expect(tab).toHaveURL(`${PAGES_URL}/handshake-apply.html`);

  const { application_id: id } = only(
    await api<{ application_id: string }[]>(request, "/api/copilot/waiting"),
  );
  const events = await api<{ items: { kind: string }[] }>(request, `/api/events?entity_id=${id}`);
  expect(events.items.map((e) => e.kind)).toEqual(
    expect.arrayContaining(["copilot_answers", "copilot_filled"]),
  );
  const app = await api<{ status: string }>(request, `/api/applications/${id}`);
  expect(app.status).toBe("approved");

  // Only the user's word moves it on.
  popup.once("dialog", (dialog) => void dialog.accept());
  await popup.getByRole("button", { name: "I submitted it" }).click();
  await expect(popup.locator("#message")).toContainText("Recorded");
  const after = await api<{ status: string; applied_at: string | null }>(
    request,
    `/api/applications/${id}`,
  );
  expect(after.status).toBe("submitted");
  expect(after.applied_at).not.toBeNull();
  expect(await recorded(tab)).toEqual({ submits: 0, clicks: [] });
});

test("inserts an approved LinkedIn note into the dialog the user opened", async ({
  pages,
  token,
  request,
}) => {
  const pending = await api<{ items: { id: string; subject: { channel: string } }[] }>(
    request,
    "/api/review-items?kind=outreach&status=pending",
  );
  const review = only(pending.items.filter((item) => item.subject.channel === "linkedin"));
  expect(
    (await request.post(`${API_URL}/api/review-items/${review.id}/approve`, { data: {} })).ok(),
  ).toBe(true);

  const tab = await pages.open("linkedin-connect.html");
  const popup = await pages.popup(tab);
  await connect(popup, token);

  const drafts = popup.getByLabel("Approved draft");
  await drafts.selectOption({
    label: `${LINKEDIN_CONTACT} (Engineering Manager, Platform, Pinecrest Logistics)`,
  });
  await expect(popup.locator("#draft-count")).toContainText("/300 characters (200 on a free");
  const body = (await popup.locator("#draft-body").textContent()) ?? "";
  expect(body).toContain("Hi Marcus");

  // The invitation dialog doesn't name Marcus and this isn't his profile URL, so it asks.
  const asked = new Promise<string>((done) =>
    popup.once("dialog", (dialog) => {
      done(dialog.message());
      void dialog.accept();
    }),
  );
  await popup.getByRole("button", { name: "Insert LinkedIn note" }).click();
  expect(await asked).toContain(`doesn't name ${LINKEDIN_CONTACT}`);
  await expect(popup.locator("#message")).toContainText("Draft inserted");

  await expect(tab.getByLabel("Your note")).toHaveValue(body);
  await expect(tab.getByLabel("Your note")).toHaveCSS("outline-color", "rgb(37, 99, 235)");
  expect(await recorded(tab)).toEqual({ submits: 0, clicks: [] });

  popup.once("dialog", (dialog) => void dialog.accept());
  await popup.getByRole("button", { name: "I sent it" }).click();
  await expect(popup.locator("#message")).toContainText(`note to ${LINKEDIN_CONTACT} as sent`);
  const sent = await api<{
    items: { channel: string; status: string; sent_at: string | null }[];
  }>(request, "/api/outreach-drafts?status=sent");
  // The demo also has a sent email waiting on a reply.
  expect(only(sent.items.filter((draft) => draft.channel === "linkedin")).sent_at).not.toBeNull();
});

test("sends the description of the listing the user has open, only when they click", async ({
  pages,
  token,
  request,
}) => {
  type Listed = { items: { id: string; title: string; has_description: boolean }[] };
  const waiting = await api<Listed>(request, "/api/jobs?needs_description=true");
  const job = only(waiting.items.filter((item) => item.title === WAITING_JOB));
  expect(job.has_description).toBe(false);

  const tab = await pages.open("linkedin-job.html");
  const popup = await pages.popup(tab);
  await connect(popup, token);

  // Not a board's listing, so it's taken for the company's own page for a job Teky has, and
  // matched by title and company alone, so it asks first.
  const asked = new Promise<string>((done) =>
    popup.once("dialog", (dialog) => {
      done(dialog.message());
      void dialog.accept();
    }),
  );
  await popup.getByRole("button", { name: "Send this job to Teky" }).click();
  expect(await asked).toBe(`Is this page for ${WAITING_JOB} — ${WAITING_COMPANY}?`);
  await expect(popup.locator("#message")).toContainText(`Tied this page to ${WAITING_JOB}`);

  const detail = await api<{ description: string | null; description_source: string | null }>(
    request,
    `/api/jobs/${job.id}`,
  );
  expect(detail.description_source).toBe("extension");
  expect(detail.description).toMatch(/^About the job\nFernhollow Robotics builds the fleet/);
  expect(detail.description).toContain("- Python or Go, SQL, and some Docker");
  for (const elsewhere of ["555-0177", "new grad\n", "Quillon", "See more", "Easy Apply"]) {
    expect(detail.description).not.toContain(elsewhere);
  }
  // Read off the page, with nothing clicked, submitted or navigated there.
  expect(await recorded(tab)).toEqual({ submits: 0, clicks: [] });
  await expect(tab).toHaveURL(`${PAGES_URL}/linkedin-job.html`);
  const after = await api<Listed>(request, "/api/jobs?needs_description=true");
  expect(after.items.map((item) => item.id)).not.toContain(job.id);
});
