import { expect, test, type Page } from "@playwright/test";

// What `teky seed-demo` puts in the database; see backend/src/teky/services/demo.py.
const IN_REVIEW = "Backend Engineer, New Grad";
const IN_REVIEW_COMPANY = "Halcyon Robotics";
const STUCK = "Software Engineer I, Data Platform";

function queueGroup(page: Page, name: string) {
  return page.getByRole("region", { name });
}

test.describe.configure({ mode: "serial" });

test("the review queue shows the seeded items", async ({ page }) => {
  await page.goto("/review");

  await expect(page.getByRole("heading", { level: 2 })).toHaveText([
    "Applications",
    "Needs a human",
    "Outreach",
  ]);
  const applications = queueGroup(page, "Applications");
  await expect(applications.getByRole("article")).toHaveCount(1);
  await expect(applications).toContainText(IN_REVIEW);
  await expect(applications).toContainText(IN_REVIEW_COMPANY);
  // The demo's essay draft sits below the confidence bar, so a person reads it first.
  await expect(applications).toContainText("form: 1 to check");

  const stuck = queueGroup(page, "Needs a human");
  await expect(stuck).toContainText("visa sponsorship");
  await expect(stuck).toContainText("form: 2 blockers, 1 unanswered");

  const outreach = queueGroup(page, "Outreach");
  await expect(outreach.getByRole("article")).toHaveCount(3);
  await expect(outreach).toContainText(`To Priya Natarajan at ${IN_REVIEW_COMPANY}`);
  await expect(outreach).toContainText("To Marcus Bell at Pinecrest Logistics");
  // The one follow-up to an unanswered email.
  await expect(outreach).toContainText("To Sam Okafor at Pinecrest Logistics");
});

test("the application workspace shows the resume diff and PDF", async ({ page, request }) => {
  await page.goto("/review");
  await queueGroup(page, "Applications").getByRole("link", { name: "Open" }).click();

  await expect(page).toHaveURL(/\/applications\/[0-9a-f-]{36}$/);
  await expect(page.getByRole("heading", { level: 1, name: IN_REVIEW })).toBeVisible();

  // The PDF is what opens first.
  const pdf = page.getByTitle("Tailored resume PDF");
  await expect(pdf).toBeVisible();
  const response = await request.get((await pdf.getAttribute("src"))!);
  expect(response.ok()).toBe(true);
  expect(response.headers()["content-type"]).toContain("application/pdf");
  await expect(
    page.getByRole("link", { name: "Resume (opens the PDF in a new tab)" }),
  ).toHaveAttribute("href", (await pdf.getAttribute("src"))!);

  await page.getByRole("tab", { name: "Changes" }).click();
  const summary = page.getByRole("list", { name: "Summary of changes" });
  await expect(summary).toContainText("2 rewritten");
  await expect(summary).toContainText("1 fell back to the original");

  const rewrite = page.locator("li[data-change=rewritten]").filter({ hasText: "rate-limiting" });
  await expect(rewrite.getByText("Original")).toBeVisible();
  await expect(rewrite.getByText("On the page")).toBeVisible();
  await expect(rewrite.locator("ins").first()).toBeVisible();

  const fallback = page.locator("li[data-change=fallback]");
  await expect(fallback.getByText("Fallback")).toBeVisible();
  await expect(fallback).toContainText("ownership");

  const cut = page.getByRole("region", { name: "Cut to fit one page" });
  await expect(cut.getByText("Whole entry cut")).toBeVisible();
  await expect(cut.locator("li[data-change=cut]")).toHaveCount(3);

  const people = page.getByRole("list", { name: "People" });
  await expect(people.getByRole("listitem")).toHaveCount(3);
  const omar = people.getByRole("listitem", { name: "Omar Haddad" });
  await expect(omar).toContainText("Hiring manager");
  await expect(omar).toContainText("Invalid");
  await expect(
    people.getByRole("listitem", { name: "Lena Park" }).getByRole("link", { name: /LinkedIn/ }),
  ).toHaveAttribute("target", "_blank");
});

test("dark mode draws select option lists dark", async ({ page }) => {
  await page.emulateMedia({ colorScheme: "dark" });
  await page.goto("/review");
  await queueGroup(page, "Needs a human").getByRole("link", { name: "Open" }).click();
  const select = page
    .getByRole("row")
    .filter({ hasText: "visa sponsorship" })
    .getByRole("combobox");
  await expect(select).toBeVisible();
  // The browser paints a select's popup from color-scheme; without it the list is light.
  expect(await select.evaluate((el) => getComputedStyle(el).colorScheme)).toBe("dark");
  const option = await select
    .locator("option")
    .first()
    .evaluate((el) => {
      const probe = document.createElement("div");
      probe.style.backgroundColor = "var(--popover)";
      probe.style.color = "var(--popover-foreground)";
      document.body.append(probe);
      const want = getComputedStyle(probe);
      const got = getComputedStyle(el);
      const result = {
        background: [got.backgroundColor, want.backgroundColor],
        color: [got.color, want.color],
      };
      probe.remove();
      return result;
    });
  expect(option.background[0]).toBe(option.background[1]);
  expect(option.color[0]).toBe(option.color[1]);
});

test("the theme choice overrides the OS and survives a reload", async ({ page }) => {
  await page.emulateMedia({ colorScheme: "dark" });
  await page.goto("/review");
  await queueGroup(page, "Needs a human").getByRole("link", { name: "Open" }).click();
  const select = page
    .getByRole("row")
    .filter({ hasText: "visa sponsorship" })
    .getByRole("combobox");
  const scheme = () => select.evaluate((el) => getComputedStyle(el).colorScheme);
  const theme = page.getByRole("radiogroup", { name: "Theme" });
  await expect(select).toBeVisible();
  expect(await scheme()).toBe("dark");

  await theme.getByRole("radio", { name: "Light" }).check();
  await expect.poll(scheme).toBe("light");
  await page.reload();
  await expect(select).toBeVisible();
  expect(await scheme()).toBe("light");
  await expect(theme.getByRole("radio", { name: "Light" })).toBeChecked();

  await theme.getByRole("radio", { name: "System" }).check();
  await expect.poll(scheme).toBe("dark");
});

test("a stuck application's form can be answered from its workspace", async ({ page }) => {
  await page.goto("/review");
  await queueGroup(page, "Needs a human").getByRole("link", { name: "Open" }).click();
  await expect(page.getByRole("heading", { level: 1, name: STUCK })).toBeVisible();

  await expect(page.getByRole("tab", { name: "Form" })).toHaveAttribute("aria-selected", "true");
  await expect(page.getByRole("note")).toContainText("Dry run is on.");
  const blockers = page.getByRole("region", { name: "Blockers" });
  await expect(blockers).toContainText("Teky stopped before submitting: 2 blockers");

  const screenshot = page.getByRole("img", { name: /before submitting/ });
  await expect(screenshot).toBeVisible();
  await expect
    .poll(() => screenshot.evaluate((img: HTMLImageElement) => img.naturalWidth))
    .toBeGreaterThan(0);

  const sponsorship = page.getByRole("row").filter({ hasText: "visa sponsorship" });
  await sponsorship.getByRole("combobox").selectOption("No");
  await sponsorship.getByRole("button", { name: "Save" }).click();

  await expect(page.getByText("Answer saved")).toBeVisible();
  await expect(sponsorship.getByText("You", { exact: true })).toBeVisible();
  await expect(blockers).toContainText("Teky stopped before submitting: 1 blocker");

  await page.reload();
  await expect(
    page.getByRole("row").filter({ hasText: "visa sponsorship" }).getByText("No", { exact: true }),
  ).toBeVisible();
});

test("a prepared form's screenshot opens full size and zooms", async ({ page }) => {
  await page.goto("/review");
  await queueGroup(page, "Needs a human").getByRole("link", { name: "Open" }).click();
  await expect(page.getByRole("heading", { level: 1, name: STUCK })).toBeVisible();

  await page.getByRole("button", { name: /Open .*before submitting full size/ }).click();
  const viewer = page.getByRole("dialog", { name: /before submitting/ });
  const image = viewer.getByRole("img", { name: /before submitting/ });
  await expect(image).toBeVisible();
  await expect
    .poll(() => image.evaluate((img: HTMLImageElement) => img.naturalWidth))
    .toBeGreaterThan(0);

  await viewer.getByRole("button", { name: "100%" }).click();
  await expect(viewer.getByRole("status", { name: "Zoom level" })).toHaveText("100%");
  const natural = await image.evaluate((img: HTMLImageElement) => img.naturalWidth);
  await expect.poll(() => image.evaluate((img) => img.getBoundingClientRect().width)).toBe(natural);

  // Ctrl+wheel keeps the point under the cursor where it was. The demo screenshot is 640px wide,
  // so zoom until it overflows both ways first.
  for (let i = 0; i < 4; i++) await viewer.getByRole("button", { name: "Zoom in" }).click();
  await expect(viewer.getByRole("status", { name: "Zoom level" })).toHaveText("300%");
  const box = (await viewer.getByTestId("screenshot-viewport").boundingBox())!;
  const cursor = { x: box.x + box.width * 0.7, y: box.y + box.height * 0.6 };
  const underCursor = () =>
    image.evaluate((img, c) => {
      const r = img.getBoundingClientRect();
      return { x: (c.x - r.left) / r.width, y: (c.y - r.top) / r.height };
    }, cursor);
  const before = await underCursor();
  await page.mouse.move(cursor.x, cursor.y);
  await page.keyboard.down("Control");
  await page.mouse.wheel(0, -100);
  await page.keyboard.up("Control");
  await expect(viewer.getByRole("status", { name: "Zoom level" })).toHaveText("385%");
  const after = await underCursor();
  expect(after.x).toBeCloseTo(before.x, 2);
  expect(after.y).toBeCloseTo(before.y, 2);

  await page.keyboard.press("Escape");
  await expect(viewer).toBeHidden();
  await expect(page.getByRole("img", { name: /before submitting/ })).toHaveCount(1);
});

test("approving an application takes it out of the queue", async ({ page }) => {
  await page.goto("/review");
  await queueGroup(page, "Applications").getByRole("link", { name: "Open" }).click();
  await expect(page.getByRole("heading", { level: 1, name: IN_REVIEW })).toBeVisible();

  await page.getByRole("button", { name: "Approve" }).click();
  const confirm = page.getByRole("dialog", { name: "Approve this application?" });
  await expect(confirm).toContainText(`${IN_REVIEW} at ${IN_REVIEW_COMPANY}`);
  await confirm.getByRole("button", { name: "Approve" }).click();

  await expect(page.getByText("Application approved")).toBeVisible();
  await expect(
    page.getByText("Nothing waiting on you: this application is approved."),
  ).toBeVisible();

  await page.goto("/review");
  await expect(queueGroup(page, "Outreach")).toBeVisible();
  await expect(queueGroup(page, "Applications")).toHaveCount(0);
  await expect(page.getByText(IN_REVIEW, { exact: true })).toHaveCount(0);
});

test("outreach shows a replied thread and a draft's check results", async ({ page }) => {
  await page.goto("/outreach?status=replied");
  await page.getByRole("button", { name: /Fellow Northfield State grad/ }).click();
  const thread = page.getByRole("dialog").getByRole("region", { name: "Thread" });
  await expect(thread).toContainText("Replied");

  await page.goto("/outreach");
  await page.getByRole("button", { name: "Backend Engineer, New Grad application" }).click();
  const dialog = page.getByRole("dialog");
  await expect(dialog.getByRole("list", { name: "Check results" })).toContainText(
    "hope this finds you well",
  );
  await expect(dialog.getByLabel("Body")).toBeEditable();
  await expect(dialog).toContainText("/150 words");
});

test("the jobs list filters through the URL", async ({ page }) => {
  await page.goto("/jobs");
  const rows = page.getByRole("row").filter({ has: page.getByRole("link") });

  // Seven open jobs; the closed one only shows when asked for.
  await expect(rows).toHaveCount(7);
  const halcyon = rows.filter({ hasText: IN_REVIEW });
  await expect(halcyon).toContainText("LinkedIn");
  await expect(halcyon).toContainText("Greenhouse");
  await expect(rows.filter({ hasText: "Junior Python Developer" })).toContainText("Handshake");
  await expect(
    page.getByRole("link", { name: "Senior Staff Engineer, Infrastructure" }),
  ).toHaveCount(0);

  await page.getByLabel("Search titles").fill("platform");
  await expect(page).toHaveURL(/[?&]q=platform/);
  await expect(rows).toHaveCount(2);
  await expect(rows.filter({ hasText: "Platform Engineer (Entry Level)" })).toContainText(
    "Pinecrest Logistics",
  );

  await page.getByRole("button", { name: "Clear filters" }).click();
  await expect(rows).toHaveCount(7);

  await page.getByRole("combobox", { name: "Minimum fit" }).click();
  await page.getByRole("option", { name: "80%+" }).click();
  await expect(page).toHaveURL(/[?&]min_fit=80/);
  await expect(rows).toHaveCount(2);
  await expect(page.getByRole("link", { name: IN_REVIEW })).toBeVisible();
  await expect(
    page.getByRole("link", { name: "Software Engineer I, Data Platform" }),
  ).toBeVisible();

  await page.getByRole("button", { name: "Clear filters" }).click();
  await page.getByRole("combobox", { name: "Status" }).click();
  await page.getByRole("option", { name: "Closed" }).click();
  // The seeded history: twelve applications from past weeks whose postings have since closed.
  await expect(rows).toHaveCount(13);
  const closed = rows.filter({ hasText: "Senior Staff Engineer, Infrastructure" });
  await expect(closed).toContainText("Orchard Labs");

  await closed.getByRole("link").click();
  await expect(
    page.getByRole("heading", { level: 1, name: "Senior Staff Engineer, Infrastructure" }),
  ).toBeVisible();
});

test("approved copilot applications wait on the applications page", async ({ page }) => {
  await page.goto("/applications");

  const row = page.getByRole("listitem", { name: "Junior Python Developer at Copperleaf Health" });
  await expect(page.getByRole("heading", { name: "Copilot queue" })).toBeVisible();
  await expect(row.getByRole("link", { name: /Open listing/ })).toHaveAttribute(
    "href",
    "https://handshake.example.com/jobs/demo-copperleafhealth",
  );
  await expect(row.getByRole("link", { name: "Resume PDF" })).toBeVisible();
});

test("settings show the preferences file and running config", async ({ page }) => {
  await page.goto("/settings");
  await expect(page.getByRole("heading", { name: "Search preferences" })).toBeVisible();
  await expect(page.getByText("America/New_York", { exact: true })).toBeVisible();
  await expect(page.getByRole("heading", { name: "Outreach" })).toBeVisible();
  await expect(page.getByText("Weekdays 09:00–17:00 America/New_York")).toBeVisible();
  await expect(
    page.getByText("Dry run: Teky fills the form and stops before submit"),
  ).toBeVisible();
});

test("pairing the extension shows its connection code once", async ({ page }) => {
  await page.goto("/settings");
  // The pairings load on the client, so once they show the form is hydrated and keeps its input.
  // The onboarding spec may have paired one already.
  await expect(
    page.getByText("No browser is paired yet.").or(page.getByRole("list", { name: "Pairings" })),
  ).toBeVisible();
  await page.getByLabel("Label").fill("e2e browser");
  await page.getByRole("button", { name: "Pair the extension" }).click();

  await expect(page.getByLabel("Connection code", { exact: true })).not.toHaveValue("");
  await expect(page.getByRole("list", { name: "Pairings" })).toContainText("e2e browser");
  await page.getByRole("button", { name: "Done" }).click();
  await expect(page.getByLabel("Connection code", { exact: true })).toHaveCount(0);
});
