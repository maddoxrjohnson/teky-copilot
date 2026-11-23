import { fireEvent, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { ScreenshotViewer } from "./screenshot-viewer";

const SRC = "/api/applications/7/screenshots/prepared?v=1";
const CAPTION = "The form as Teky filled it in, before submitting";

async function openViewer() {
  const user = userEvent.setup();
  render(<ScreenshotViewer src={SRC} caption={CAPTION} />);
  await user.click(screen.getByRole("button", { name: `Open ${CAPTION} full size` }));
  const dialog = screen.getByRole("dialog", { name: CAPTION });
  const image = within(dialog).getByRole("img", { name: CAPTION });
  // jsdom never decodes images, so give it the size a real screenshot would have.
  Object.defineProperty(image, "naturalWidth", { configurable: true, value: 1200 });
  fireEvent.load(image);
  return { user, dialog, image };
}

function zoomLevel() {
  return screen.getByRole("status", { name: "Zoom level" });
}

afterEach(() => {
  vi.restoreAllMocks();
});

// jsdom lays nothing out, so give the viewer a 756px-wide box: a 1200px screenshot fits at 63%.
function stubViewportWidth() {
  vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockImplementation(function (
    this: HTMLElement,
  ) {
    return this.dataset.testid === "screenshot-viewport" ? 756 : 0;
  });
}

describe("ScreenshotViewer", () => {
  it("shows one lazy thumbnail until opened", () => {
    render(<ScreenshotViewer src={SRC} caption={CAPTION} />);

    const images = screen.getAllByRole("img", { name: /before submitting/ });
    expect(images).toHaveLength(1);
    expect(images[0]).toHaveAttribute("loading", "lazy");
    expect(images[0]).toHaveAttribute("src", SRC);
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("opens the image full size, fitted to the width", async () => {
    const { dialog, image } = await openViewer();

    expect(image).toHaveAttribute("src", SRC);
    expect(image.style.maxWidth).toBe("100%");
    expect(image.style.width).toBe("");
    expect(within(dialog).getByRole("button", { name: "Fit" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
  });

  it("switches between fit, natural size and zoom steps", async () => {
    const { user, dialog, image } = await openViewer();

    await user.click(within(dialog).getByRole("button", { name: "100%" }));
    expect(zoomLevel()).toHaveTextContent("100%");
    expect(image.style.width).toBe("1200px");
    expect(within(dialog).getByRole("button", { name: "Fit" })).toHaveAttribute(
      "aria-pressed",
      "false",
    );

    await user.click(within(dialog).getByRole("button", { name: "Zoom in" }));
    expect(zoomLevel()).toHaveTextContent("125%");
    expect(image.style.width).toBe("1500px");

    await user.click(within(dialog).getByRole("button", { name: "Zoom out" }));
    await user.click(within(dialog).getByRole("button", { name: "Zoom out" }));
    expect(zoomLevel()).toHaveTextContent("75%");
    expect(image.style.width).toBe("900px");

    await user.click(within(dialog).getByRole("button", { name: "Fit" }));
    expect(image.style.width).toBe("");
    expect(image.style.maxWidth).toBe("100%");
  });

  it("fits a wide screenshot below 100% and steps from there", async () => {
    stubViewportWidth();
    const { user, dialog, image } = await openViewer();

    expect(zoomLevel()).toHaveTextContent("63%");
    expect(image.style.maxWidth).toBe("100%");

    await user.click(within(dialog).getByRole("button", { name: "Zoom in" }));
    expect(zoomLevel()).toHaveTextContent("75%");
    expect(image.style.width).toBe("900px");

    await user.click(within(dialog).getByRole("button", { name: "Fit" }));
    await user.click(within(dialog).getByRole("button", { name: "Zoom out" }));
    expect(zoomLevel()).toHaveTextContent("50%");
    expect(image.style.width).toBe("600px");
  });

  it("stops at the smallest and largest zoom", async () => {
    const { user, dialog } = await openViewer();

    const zoomIn = within(dialog).getByRole("button", { name: "Zoom in" });
    for (let i = 0; i < 12; i++) await user.click(zoomIn);
    expect(zoomLevel()).toHaveTextContent("400%");
    expect(zoomIn).toBeDisabled();

    const zoomOut = within(dialog).getByRole("button", { name: "Zoom out" });
    for (let i = 0; i < 12; i++) await user.click(zoomOut);
    expect(zoomLevel()).toHaveTextContent("25%");
    expect(zoomOut).toBeDisabled();
  });

  it("zooms with + and - and fits with 0", async () => {
    const { user, image } = await openViewer();

    await user.keyboard("+");
    expect(zoomLevel()).toHaveTextContent("125%");
    expect(image.style.width).toBe("1500px");

    await user.keyboard("-");
    await user.keyboard("-");
    expect(zoomLevel()).toHaveTextContent("75%");

    await user.keyboard("0");
    expect(image.style.width).toBe("");
    expect(image.style.maxWidth).toBe("100%");
  });

  it("takes the zoom keys wherever focus is in the dialog", async () => {
    const { user, dialog, image } = await openViewer();

    await user.click(image);
    await user.keyboard("+");
    expect(zoomLevel()).toHaveTextContent("125%");

    within(dialog).getByRole("button", { name: "Close" }).focus();
    await user.keyboard("+");
    expect(zoomLevel()).toHaveTextContent("150%");
  });

  it("zooms one wheel notch at a time, in pixels or lines", async () => {
    const { dialog, image } = await openViewer();
    const viewport = within(dialog).getByTestId("screenshot-viewport");

    fireEvent.wheel(viewport, { deltaY: -100, ctrlKey: true });
    const afterPixels = parseFloat(image.style.width);
    expect(afterPixels).toBeGreaterThan(1200);
    expect(afterPixels).toBeLessThan(1200 * 1.35);

    fireEvent.wheel(viewport, { deltaY: -3, deltaMode: 1, ctrlKey: true });
    const afterLines = parseFloat(image.style.width);
    expect(afterLines).toBeGreaterThan(afterPixels);
    expect(afterLines).toBeLessThan(afterPixels * 1.35);
  });

  it("zooms with ctrl+wheel but lets a plain wheel scroll", async () => {
    const { dialog, image } = await openViewer();
    const viewport = within(dialog).getByTestId("screenshot-viewport");

    fireEvent.wheel(viewport, { deltaY: -100 });
    expect(image.style.width).toBe("");

    const pinch = fireEvent.wheel(viewport, { deltaY: -100, ctrlKey: true });
    expect(pinch).toBe(false);
    expect(parseFloat(image.style.width)).toBeGreaterThan(1200);
  });

  it("links to the image in a new tab", async () => {
    const { dialog } = await openViewer();

    const link = within(dialog).getByRole("link", { name: "Open in new tab" });
    expect(link).toHaveAttribute("href", SRC);
    expect(link).toHaveAttribute("target", "_blank");
  });

  it("closes with the close button and with Escape", async () => {
    const { user, dialog } = await openViewer();

    await user.click(within(dialog).getByRole("button", { name: "Close" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: `Open ${CAPTION} full size` }));
    expect(screen.getByRole("dialog", { name: CAPTION })).toBeInTheDocument();
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });
});
