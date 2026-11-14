import { act, configure, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import type { ResumeImport } from "@/lib/api/types";
import { makeMasterResume, makeResumeImport } from "@/test/fixtures";
import { apiError, mockApi } from "@/test/msw";
import { renderWithProviders } from "@/test/render";
import { server } from "@/test/server";

import { ResumeStep } from "./resume-step";

// Reading is polled every 2 s, so a finished read shows up after one interval.
configure({ asyncUtilTimeout: 4000 });

function pdf(bytes = 1000, name = "resume.pdf") {
  return new File([new Uint8Array(bytes)], name, { type: "application/pdf" });
}

function serveImport(states: ResumeImport[], hasMaster = false) {
  let reads = 0;
  server.use(
    mockApi.get("/api/resume/import", () => states[Math.min(reads++, states.length - 1)]),
    mockApi.get("/api/resume/master", () =>
      hasMaster
        ? makeMasterResume()
        : apiError(404, "not_found", "no master resume; see resume/example.yaml"),
    ),
  );
}

function renderStep() {
  const props = { onNext: vi.fn(), onKeep: vi.fn(), onUploaded: vi.fn() };
  return { ...renderWithProviders(<ResumeStep {...props} />), props };
}

describe("uploading the resume", () => {
  // Sits through one real 2 s poll, too close to the default 5 s under the pre-push load.
  it("sends the PDF as a form and waits while Teky reads it", async () => {
    const ready = makeResumeImport({ status: "ready", master: makeMasterResume() });
    serveImport([makeResumeImport(), ready]);
    const uploads: { type: string | null; file: FormDataEntryValue | null }[] = [];
    server.use(
      mockApi.post(
        "/api/resume/upload",
        async ({ request }) => {
          const type = request.headers.get("content-type");
          const form = await request.formData();
          uploads.push({ type, file: form.get("file") });
          return makeResumeImport({ status: "reading" });
        },
        202,
      ),
    );
    const { user, props } = renderStep();

    await user.upload(await screen.findByLabelText("Choose a PDF"), pdf());

    expect(await screen.findByText("Reading your resume…")).toBeVisible();
    expect(screen.getByRole("button", { name: "Next" })).toBeDisabled();
    expect(await screen.findByText(/Teky has read your resume/)).toBeVisible();
    expect(uploads).toHaveLength(1);
    expect(uploads[0].type).toMatch(/^multipart\/form-data; boundary=/);
    // jsdom's File loses its name crossing into Node's FormData; the bytes still arrive.
    expect((uploads[0].file as Blob).size).toBe(1000);
    expect(props.onUploaded).toHaveBeenCalled();

    await user.click(screen.getByRole("button", { name: "Next" }));
    expect(props.onNext).toHaveBeenCalled();
  }, 15_000);

  it.each([
    [413, "too_large", "This file is over 5 MB. Save a smaller PDF and try again."],
    [
      422,
      "not_pdf",
      "Teky can’t open this file as a PDF. Export your resume as a PDF and try again.",
    ],
    [
      422,
      "too_long",
      "This PDF is too long to be a resume. Upload just your resume, 10 pages at most.",
    ],
    [
      422,
      "no_text",
      "This PDF has no text in it, probably a scan. Export it from Word or Google Docs as a PDF and try again.",
    ],
    [409, "conflict", "the demo can't save changes"],
    [503, "unavailable", "Teky can’t read resumes right now. Try again in a few minutes."],
  ])("explains a %i %s refusal in plain words", async (status, code, message) => {
    serveImport([makeResumeImport()]);
    server.use(
      mockApi.post("/api/resume/upload", () =>
        apiError(status, code, status === 409 ? message : "raw detail"),
      ),
    );
    const { user, props } = renderStep();

    await user.upload(await screen.findByLabelText("Choose a PDF"), pdf());

    expect(await screen.findByText(message)).toBeVisible();
    expect(screen.getByRole("button", { name: "Next" })).toBeDisabled();
    expect(props.onUploaded).not.toHaveBeenCalled();
  });

  it("won't send a file over 5 MB", async () => {
    serveImport([makeResumeImport()]);
    const sent = vi.fn();
    server.use(mockApi.post("/api/resume/upload", sent));
    const { user } = renderStep();

    await user.upload(await screen.findByLabelText("Choose a PDF"), pdf(5 * 1024 * 1024 + 1));

    expect(
      await screen.findByText("This file is over 5 MB. Save a smaller PDF and try again."),
    ).toBeVisible();
    expect(sent).not.toHaveBeenCalled();
  });

  it("shows why a read failed and lets him upload again", async () => {
    const failed = makeResumeImport({ status: "failed", error: "The PDF couldn't be read." });
    const ready = makeResumeImport({ status: "ready", master: makeMasterResume() });
    serveImport([failed, ready]);
    server.use(
      mockApi.post("/api/resume/upload", () => makeResumeImport({ status: "reading" }), 202),
    );
    const { user } = renderStep();

    expect(await screen.findByText("The PDF couldn't be read.")).toBeVisible();
    expect(screen.getByRole("button", { name: "Next" })).toBeDisabled();

    await user.upload(screen.getByLabelText("Choose a PDF"), pdf());

    expect(await screen.findByText(/Teky has read your resume/)).toBeVisible();
    expect(screen.queryByText("The PDF couldn't be read.")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Next" })).toBeEnabled();
  });

  it("offers to keep a resume that is already saved", async () => {
    serveImport([makeResumeImport()], true);
    const { user, props } = renderStep();

    await user.click(await screen.findByRole("button", { name: "Keep my current resume" }));

    expect(props.onKeep).toHaveBeenCalled();
  });

  it("brings the upload back when reading runs long", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      serveImport([makeResumeImport({ status: "reading", uploaded_at: "2026-11-13T12:00:00Z" })]);
      renderStep();

      expect(await screen.findByText("Reading your resume…")).toBeVisible();
      expect(screen.queryByLabelText("Choose a PDF")).not.toBeInTheDocument();

      await act(() => vi.advanceTimersByTimeAsync(2 * 60 * 1000));

      expect(screen.getByText(/This is taking longer than usual/)).toBeVisible();
      expect(screen.getByLabelText("Choose a PDF")).toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });
});
